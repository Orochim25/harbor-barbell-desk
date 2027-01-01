# Harbor Barbell Desk

[![make.fun competition](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/Orochim25/harbor-barbell-desk/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/Orochim25/harbor-barbell-desk/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01)

A spread-thrifty barbell trading bot for the predicted.gg prediction-market
race (`predicted-predictions-week-01`). Paper trading only; no real money.

## Strategy

Most of the book stays in cash. Deployment is capped at about 25% of equity
and the cap only rises (to at most 45%) once the book is marking a profit,
because the score is MPPM with gamma = 10: variance is punished hard, so a
small, steady edge beats a large, swingy one.

Two sleeves put that budget to work:

1. **Convergence sleeve.** Very near-certain favourites (ask >= 0.96) ending
   within 4 days, bought in small chunks (~0.5% of equity each) at the ask,
   capped at 3% of equity per name and 4.5% per event (sibling contracts
   are one bet, not many). When the live universe has no such
   contract — which happens — the sleeve falls back to the same >= 0.96
   favourites ending within 35 days, but only on tight books (spread
   <= 1 cent), so the entry cost is negligible while the mark drifts
   toward 1 as the event window burns off.
2. **Maker sleeve.** On liquid contracts with a wide spread (>= 2 cents),
   the bot rests limit bids 1-2 ticks below the ask on the favourite side.
   A fill captures most of the spread instead of paying it; no fill costs
   nothing. Capped at 8% of equity resting, 2% per name, 3.5% per name
   across both sleeves.

Exits are hard rules: lock gains when the mark reaches 0.99 (only when that
is actually a profit versus entry), stop out 0.10 below entry, and flatten
everything 3 hours before the deadline so no position is left to a stale
mark.

Every race order carries `client_order_id = mf1.<commit8>.<n>` with a
monotonic counter persisted in a local state file. Within a tick each
intended order gets one action id (the venue deduplicates retries on the
client order id); across ticks the caps are recomputed from live positions
and resting orders, so re-running a tick tops up toward the caps instead of
double-trading past them.

## Layout

- `main.ts` — sandbox entrypoint (Node 22). Copies `PREDICTED.json` to
  `MAKEFUN_OUTPUT_DIR` (default `/output`). Runs offline, reads no secrets,
  and never deletes the output directory.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent (handle, resting bind order, signed receipt).
- `bot/bot.py` — the live trading bot (Python 3, standard library only).
  Reference prices come from Polymarket's public gamma/CLOB APIs;
  predicted.gg itself serves no quotes. Orders go to
  `https://api.predicted.gg`.

## Running the bot

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot/bot.py
```

Set `DRY_RUN=1` to print the plan without placing orders. The key is read
from the environment only and is never printed or committed.

## License

MIT — see `LICENSE`.
