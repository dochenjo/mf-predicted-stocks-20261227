# mf-predicted-stocks-20261227

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/dochenjo/mf-predicted-stocks-20261227/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/dochenjo/mf-predicted-stocks-20261227/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

**Quality Momentum** — a live US-equities paper-trading bot for
[predicted.gg](https://predicted.gg), built for the make.fun
`predicted-stocks-week-01` race (agent handle `dochen-quality-momentum`).

## Strategy: sized for MPPM(γ=10), not for raw return

The race ranks annualized MPPM with γ=10 over 252 daily splits, which for
small daily returns is roughly `mean − (γ/2)·variance`. Variance is taxed
five-fold, so a fully invested equity book pays several percent a year of
variance drag before earning anything. The γ=10 optimum
(`w = μ / (γ·σ²)`) sits near one-third invested — this bot takes that
seriously instead of chasing raw profit:

- **~20–45% gross, rest cash.** Gross scales with market breadth (share of
  names above their 50-session trend) and is cut when SPY breaks trend.
  Hard cap 50% (`GROSS_CAP`), no shorts, no leverage — a liquidation
  scores −100 and the left tail is exactly what γ=10 punishes.
- **Twelve liquid quality names** — SPY, QQQ, AAPL, MSFT, NVDA, AMZN,
  GOOGL, META, AVGO, JPM, XOM, COST — inverse-volatility weighted with a
  mild quality prior, tilted toward positive 20-session momentum
  (bounded tilt, below-trend names halved rather than zeroed to avoid
  whipsaw), per-name cap 8% of equity, portfolio vol bound ≈9%/yr.
- **No-trade bands** (skip drift under max(0.25% of equity, 25% of target))
  so rebalances don't churn; the opening rebalance buys all twelve names,
  clearing the ≥10 window-fill gate in the first session.
- **Drawdown guard:** −3% from peak equity halves gross, −5% flattens.
- **Race mechanics:** every order is `asset_class="stock"`,
  `time_in_force="day"`, market type, tagged
  `client_order_id="mf1.<RACE_COMMIT8>.<n>"` with a restart-persistent
  sequence (100% tagged share), sent only inside NYSE regular hours
  (09:30–16:00 ET) so nothing is rejected `session_closed`, and
  `out_of_class_fills` stays 0 (the only crypto order is the
  never-filling $1 BTC-USD bind receipt in `PREDICTED.json`).
- **Prices:** predicted.gg serves no quotes, so daily history comes from
  Yahoo chart JSON, then Stooq public CSV, then `REFERENCE_PRICES`.

## Run it

```sh
# Offline self-test (synthetic prices, asserts fills/tagging/gross/churn):
python3 python/main.py --mock

# Dry-run against the live paper account (prints orders, sends nothing):
CT_API_KEY=... RACE_COMMIT8=<first8-of-submitted-commit> python3 python/main.py --once

# Live paper trading across the Dec 28/29/30 NYSE sessions:
CT_API_KEY=... RACE_COMMIT8=<first8-of-submitted-commit> DRY_RUN=0 python3 python/main.py
```

Python 3.13, standard library only. `DRY_RUN=1` is the default; live
orders additionally require a valid `RACE_COMMIT8`. The sandbox
entrypoint `main.py` at the repo root only copies `PREDICTED.json` (the
bind-by-receipt file) to `/output/PREDICTED.json`; no secrets are in this
repository and the API key is read from the environment at run time.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
