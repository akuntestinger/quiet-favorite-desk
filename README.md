# quiet-favorite-desk

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/akuntestinger/quiet-favorite-desk/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/akuntestinger/quiet-favorite-desk/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Quiet Favorite Desk is a deliberately boring prediction-market bot for the
seven-day predicted.gg race. Scoring is annualized MPPM (gamma = 10), which
punishes variance hard, so the desk hunts locked-in edges first and keeps
every other position tiny:

1. **Arbitrage first.** Each cycle scans open YES/NO pairs (tradable universe
   from predicted.gg, quotes from Polymarket's public Gamma/CLOB APIs, since
   predicted.gg serves no prices). When `ask_YES + ask_NO <= 0.99` on the same
   market, it buys equal quantities of both sides — the pair pays $1 at
   resolution either way — deploying at most 20% of equity per market across
   at most 3 markets. If one leg fills and the other is refused, the filled
   leg is sold back immediately.
2. **Favorite-convergence fallback.** Diversified favorites priced 0.92–0.96,
   12 positions × 0.5% of equity, most liquid first, preferring markets that
   resolve inside the race window. Favorites exit at bid ≥ 0.985 (take the
   convergence, don't wait for resolution) or stop out at bid ≤ 0.86, so one
   upset costs at most ~0.5% of equity.
3. **Flatten before the deadline.** Everything still held is sold from
   2027-01-02 18:00 UTC, except a contract bidding ≥ 0.97 that resolves
   before the 23:47 UTC deadline, where paying the exit spread would be the
   only way to lose money.

Only `asset_class: "prediction"` orders are ever placed, every race order is
tagged `mf1.<commit8>.<n>` with a persistent monotonic counter, and runs are
idempotent (held positions plus a local state file prevent re-entry), so the
bot is safe under cron. An accepted order is never counted as a fill:
`filled_qty` is verified from the order response and, when needed, by polling
`GET /v1/orders`; only a verified fill of at least half the target quantity
counts toward the entry-fill target, partial arbitrage legs are unwound by
their filled (not ordered) quantity, and unverified orders stay pending —
blocking re-entry — until reconciled on a later cycle. Live runs take an
exclusive file lock next to the state file (`BOT_STATE` + `.lock`), so an
overlapping cron run exits cleanly. YES/NO token mapping follows each
Polymarket market's `outcomes` field rather than assuming token order, and
arbitrage quantity is capped so a single leg cannot breach the 25%-of-equity
order cap (or available cash) even if it fills near $1 when the quoted ask
sum is absurdly small. `main.py` is the sandbox entrypoint: it only copies
`PREDICTED.json` to `/output/PREDICTED.json`. `bind.py` produces that file
from one far-below-touch resting BTC-USD bind order. No API keys are
committed; the live bot reads `CT_API_KEY` and `COMMIT8` from the environment.

## Run it

```sh
python3 bot.py --once --dry-run          # preview planned orders, place nothing
CT_API_KEY=... COMMIT8=<commit8> python3 bot.py --once   # one live cycle
CT_API_KEY=... COMMIT8=<commit8> python3 bot.py          # loop (15 min)
python3 bind.py                          # write PREDICTED.json (bind receipt)
python3 main.py                          # sandbox entrypoint: copy PREDICTED.json
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=7jnbeqfe&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
