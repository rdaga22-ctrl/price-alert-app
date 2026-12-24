# price-alert-app — offline corrections candidate, 24 December 2026

This is an offline review package, not a deployed bot. Source base: GitHub main
402a88f9a4016817a8116966dbd694c22f6e55b9 plus the earlier recoverable shared-chat
patch. The final 41-test checkpoint was never recovered.

## Approved behaviour

- Daily and 4H source zones only; 1H BOS class retired. The first actual interior
  overlap, observed on a completed 30m bar, emits one message without entry
  confirmation. 15m/30m entry watches are silent. Five-minute input is used for
  aggregation only, not as an entry or BOS timeframe.
- One source candle per zone, keyed by symbol, HTF and source close timestamp.
  Full wick band and original BOS are stored as immutable evidence; a second BOS
  from the same source does not create a new identity even after retirement.
- Both Daily and 4H may be neutral, only opposing direction blocks. Weekly is
  informational. Swing candidates use two-sided pivots; a pullback is confirmed
  by closing break of the opposite reference. Reversal requires LH/LL or HL/HH;
  an internal break does not independently flip an established trend.
- Last opposing source candle, no merged base, no displacement body threshold.
  Strict three-candle FVG anywhere within source-to-BOS span, no candle count cap.
  A filled gap does not independently retire a zone.
- Far-edge close of the zone's own higher timeframe retires it. A touch or
  departure does not retire it. A first return hands off to silent entry watch;
  LTF block invalidation/tap and HTF retirement record reasons.
- Alert includes source candle, full band, BOS/swing, HTF far-edge stop reference,
  whole-leg target, untested 40/60 informational note, 30m return count when
  history is complete, trend and sweep context. Nothing places a trade.
- Only US500: prior closed grab above 7424.1 and back below, after original BOS
  and before first return. A Daily close above 7427.60 is higher-high context,
  not a grab. Same-bar grab and return do not establish ordering; no alert.
- Retired standalone BOS, approach/reminder, noon check and tap notifications.
  Local workflow candidate checks every 15m; nothing was changed remotely.
  All experimental flags and part7.py are unchanged.

## Review limitations / before deployment

1. **News source is unresolved.** Logic accepts explicit per-provider-row boolean
   news labels; aggregates use non-news constituent ranges/closes when labelled.
   With no labels the existing feed is treated as ordinary/unclassified. No
   economic calendar, guessed size threshold, or third-party service was added.
   A trusted source and mapping to candle times are needed to make this decision
   effective on live data. It is not yet a fully operational live news filter.
2. US500 is added as the literal requested symbol. The provider's actual symbol
   mapping, entitlements, market hours and rate limits have not been validated.
   Existing FX trading-session aggregation is unchanged, including for US500;
   incomplete groups are skipped. Validate instrument/session mapping separately.
3. The original Telegram duplicate, 61-pip candle, and scan discrepancy were
   addressed structurally but cannot be replayed against their real candles
   without the exact two messages and raw JSON. The historical 41-test checkpoint
   remains unavailable. The historical-tests folder contains the recovered older
   tests verbatim. Those assert retired behaviours and are NOT a passing suite for
   these new rules; tests/ is the current offline suite.
4. Delivery uses a durable outbox. A definite rejection is retried, but an ambiguous
   timeout/crash is quarantined in delivery_review rather than automatically
   resending. This prioritizes no duplicates over guaranteed delivery; manual
   confirmation is needed for ambiguous outcomes. No retry cap was introduced.
5. Migration preserves legacy state in legacy_rules and suppresses retired
   outbox types. Legacy records often lack a source timestamp. Matching old
   returns by BOS or exact band is conservative, so unresolved legacy records
   must be reconciled with the original saved state before any deployment.
   New historical returns are not backfilled; missing market history can prevent
   a definitive first-return or speed calculation.
6. The 15m schedule is a local proposed workflow change, not a guarantee of exact
   GitHub scheduling or timely feed delivery. Only closed, complete bars count.
   Whole-leg and internal-vs-external structure are tested on synthetic fixtures,
   not yet against the user's original chart data; verify against supplied
   historical chart examples before live use. No new live calendar or broker
   connection, secrets, actual prices, or live state included.

## Verification

Run from this directory: python -m unittest discover -s tests -v
OFFLINE-TEST-RESULTS.txt contains the run with socket connections and DNS blocked.
Historical tests are preserved for comparison, not counted as passing tests.
