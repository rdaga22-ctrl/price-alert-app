"""Three-year, isolated research backtest. No Telegram, state writes or orders."""
import json, os, sys, time
from collections import Counter
from bisect import bisect_right
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError
from candles import closed_candles, combine
from scan_market import SYMBOLS, as_bars, qualifies, trend_at
from smc_alert import ordinary_touch, invalidated
from structure import scan_structure
from zone_watch import return_speed

START = datetime(2023,12,24,tzinfo=UTC)
WARMUP = START-timedelta(days=180)
END = datetime(2026,12,25,tzinfo=UTC)
FRAMES = ("Daily","4H")
SYMS = tuple(s for s in SYMBOLS if s!="US500")

def spacing():
    # Preserve credits for scheduled production runs at :02/:17/:32/:47
    # and their second data call ~61 seconds later. No parallel API calls.
    while datetime.now(UTC).minute % 15 in (0,1,2,3,4,5):
        time.sleep(15)

def download(now):
    key=os.environ.get("TWELVE_DATA_API_KEY")
    if not key: raise RuntimeError("Twelve Data credential not configured")
    data={s:{} for s in SYMS}
    failures={s:[] for s in SYMS}
    begin=WARMUP
    while begin<now:
        end=min(begin+timedelta(days=100)-timedelta(seconds=1),now)
        spacing()
        query=urlencode(dict(symbol=",".join(SYMS),interval="30min",timezone="UTC",
                             start_date=begin.strftime("%Y-%m-%d %H:%M:%S"),
                             end_date=end.strftime("%Y-%m-%d %H:%M:%S"),
                             outputsize=5000,apikey=key))
        try:
            with urlopen("https://api.twelvedata.com/time_series?"+query,timeout=90) as f:
                result=json.load(f)
        except HTTPError as e:
            result={"code":e.code}
        except (OSError,ValueError):
            result={"code":"network"}
        for s in SYMS:
            item=result.get(s,{})
            vals=item.get("values",[])
            code=item.get("code",result.get("code","empty"))
            if item.get("status")!="ok" or not vals or len(vals)>=5000:
                failures[s].append((str(begin.date()),str(end.date()),str(code)))
                continue
            for r in vals:
                data[s][r["datetime"]]=r
        print("History window",begin.date(),end.date(),"; accumulated rows:", {s:len(v) for s,v in data.items()},flush=True)
        begin+=timedelta(days=100)
        if begin<now: time.sleep(65)
    return data,failures

def hours_from_half(hourly30):
    from candles import window_start
    grouped={}
    for t,v in hourly30.items():
        h=t.replace(minute=0)
        grouped.setdefault(h,{})[t]=v
    out={}
    for h,v in sorted(grouped.items()):
        t=h+timedelta(minutes=30)
        if h in v and t in v:
            a,b=v[h],v[t]
            out[h]=(a[0],max(a[1],b[1]),min(a[2],b[2]),b[3])
    return out

def outcome(bars, idx, z):
    """First return was confirmed at close of bars[idx].
    A midpoint limit becomes active on the next bar, during the same visit.
    Never backdate a fill or assume the favourable ordering of OHLC extremes.
    """
    mid=(z.low+z.high)/2
    stop=z.low if z.bullish else z.high
    target=mid+(mid-stop)*2
    first=bars[idx]
    if not (first.low>mid if z.bullish else first.high<mid):
        return "midpoint_reached_before_alert"
    filled=False
    for bar in bars[idx+1:]:
        if not filled:
            if not ordinary_touch(bar,z.low,z.high):
                return "no_fill"
            if (bar.open<stop if z.bullish else bar.open>stop):
                return "gap_before_fill"
            if not (bar.low<=mid<=bar.high):
                continue
            filled=True
            stop_hit=bar.low<=stop if z.bullish else bar.high>=stop
            tp_hit=bar.high>=target if z.bullish else bar.low<=target
            if stop_hit:
                return "ambiguous" if tp_hit else "loss"
            if tp_hit:
                # Target may have printed before midpoint fill in this bar.
                return "ambiguous"
            continue
        stop_hit=bar.low<=stop if z.bullish else bar.high>=stop
        tp_hit=bar.high>=target if z.bullish else bar.low<=target
        if stop_hit and tp_hit: return "ambiguous"
        if stop_hit: return "loss"
        if tp_hit: return "win"
    return "open" if filled else "unfilled_at_end"

def analyze(symbol, rows, now):
    halves=closed_candles(rows,30,now)
    bars=as_bars(halves,30)
    hours=hours_from_half(halves)
    frames={f:as_bars(combine(hours,60,m,now),m) for f,m in (("Daily",1440),("4H",240))}
    structures={f:scan_structure(symbol,f,frames[f]) for f in FRAMES}
    ends=[b.end for b in bars]; start=int(START.timestamp())//60
    counts={f:Counter() for f in FRAMES}
    daily,four=structures["Daily"][0],structures["4H"][0]
    for frame in FRAMES:
        c=counts[frame]; done=set()
        for z in structures[frame][1]:
            if not qualifies(z,daily,four): continue
            key=z.source.end
            if key in done: continue
            done.add(key)
            # Match the live bot's HTF invalidation ordering.
            retired=next((p.end for p in frames[frame] if p.end>z.end and invalidated(p,z.bullish,z.low,z.high)),None)
            i0=bisect_right(ends,z.end)
            hit=None
            for i in range(i0,len(bars)):
                b=bars[i]
                if retired is not None and retired<=b.end: break
                if ordinary_touch(b,z.low,z.high):
                    hit=i; break
            if hit is None or bars[hit].end<start: continue
            b=bars[hit]
            opposing="bearish" if z.bullish else "bullish"
            if any(next((t for ts,t in reversed(h) if ts<=b.end),None)==opposing for h in (daily,four)): continue
            c["eligible_first_returns"]+=1
            impulse=return_speed(bars,z.source.end,z.end)
            pullback=return_speed(bars,z.end,b.end)
            if impulse is None or pullback is None:
                c["incomplete_speed"]+=1
                continue
            if pullback<=impulse: c["not_slow"]+=1; continue
            c["slow"]+=1
            c[outcome(bars,hit,z)]+=1
    return {"first":str(min(halves)) if halves else None,"last":str(max(halves)) if halves else None,
            "bars":len(bars),"htf_bars":{f:len(frames[f]) for f in FRAMES},
            "counts":{f:dict(counts[f]) for f in FRAMES}}

def main():
    now=min(datetime.now(UTC),END)
    rows,failures=download(now)
    result={}
    for s in SYMS:
        if failures[s]:
            result[s]={"status":"INCOMPLETE_HISTORY","failed_windows":failures[s],"rows":len(rows[s])}
        elif not rows[s]:
            result[s]={"status":"NO_DATA"}
        else:
            r=analyze(s,list(rows[s].values()),now)
            r["status"]="OK" if r["first"] and datetime.fromisoformat(r["first"])<START and datetime.fromisoformat(r["last"])>=now-timedelta(days=4) else "PARTIAL_COVERAGE"
            result[s]=r
        print("BACKTEST_RESULT",s,json.dumps(result[s],sort_keys=True),flush=True)
    print("FINAL_RESULTS",json.dumps(result,sort_keys=True),flush=True)

if __name__=="__main__": main()
