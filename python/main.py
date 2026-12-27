"""Quality Momentum — live US-equities paper bot for predicted-stocks-week-01.

Why this shape (the metric decides): the race ranks annualized
MPPM(gamma=10) over 252 daily splits. For small daily returns that is
roughly  mean - (gamma/2) * variance,  so variance is taxed five-fold:
a fully-invested equity book (sigma ~16%/yr) pays ~6.4%/yr of variance
drag before it earns anything, while a 35%-gross diversified book
(sigma ~5-6%/yr) pays ~0.7%/yr. The Kelly-style optimum for gamma=10,
w = mu / (gamma * sigma^2), sits near one-third invested for ordinary
equity premia — so this bot deliberately holds mostly cash, spreads a
modest gross across twelve liquid quality names, inverse-vol weights
them, tilts toward names with positive 20-day momentum above their
50-day trend, and de-risks on drawdown. No shorts, no leverage, ever:
a liquidation scores -100 and the left tail is what gamma=10 punishes.

Mechanics required by the race:
  * every order is asset_class="stock", time_in_force="day", market type
    (fills happen in-session; out_of_class_fills stays 0 — the only
    crypto order in this entry is the never-filling bind receipt);
  * every order carries client_order_id "mf1.<RACE_COMMIT8>.<n>" with a
    sequence number persisted across restarts, so tagged share is 100%;
  * the first rebalance buys all twelve names (each >= ~1.5% of equity),
    clearing the >=10 window-fill gate in the first session alone;
  * orders only go out inside NYSE regular hours (09:30-16:00 ET,
    weekdays) unless FORCE=1, so nothing is rejected session_closed.

predicted.gg serves no quotes, so prices/history come from public feeds:
Yahoo chart JSON first, Stooq daily CSV second, REFERENCE_PRICES last
(Stooq was unreachable from the build machine's egress; Yahoo answered).

Environment (never commit the key):
  CT_API_KEY        predicted.gg agent key (required unless --mock)
  RACE_COMMIT8      first 8 hex chars of the submitted commit (required
                    for live orders; a placeholder is used in dry-run)
  PREDICTED_API_URL / CT_API_URL   default https://api.predicted.gg
  DRY_RUN           "1" (default) prints orders without sending;
                    set DRY_RUN=0 to trade the paper account live
  GROSS_CAP         max gross exposure fraction (default 0.50)
  POLL_INTERVAL_SEC seconds between cycles (default 900)
  ONCE=1            one cycle then exit
  FORCE=1           ignore the market-hours guard
  REFERENCE_PRICES  "SPY=600.1,AAPL=260" fallback prices

Usage:
  python3 main.py --mock          # offline self-test, synthetic prices
  CT_API_KEY=... RACE_COMMIT8=... python3 main.py            # dry-run
  CT_API_KEY=... RACE_COMMIT8=... DRY_RUN=0 python3 main.py  # live paper
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

# Twelve liquid quality names: two index ETFs anchor beta, ten mega-cap /
# wide-moat singles diversify idiosyncratic risk across sectors. The prior
# is a mild quality tilt (balance-sheet / moat strength), not a forecast.
UNIVERSE: dict[str, float] = {
    "SPY": 1.20, "QQQ": 1.10, "AAPL": 1.05, "MSFT": 1.10, "NVDA": 0.90,
    "AMZN": 1.00, "GOOGL": 1.05, "META": 0.90, "AVGO": 0.85, "JPM": 0.95,
    "XOM": 0.85, "COST": 1.00,
}
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
STATE_PATH = Path(__file__).resolve().parent / ".bot_state.json"
ET = ZoneInfo("America/New_York")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def http_json(url: str, api_key: str | None = None,
              payload: dict[str, Any] | None = None, timeout: int = 30) -> Any:
    headers = {"Accept": "application/json", "User-Agent": "quality-momentum/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers,
                  method="POST" if payload is not None else "GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} {url}: "
                           f"{exc.read().decode('utf-8', 'replace')[:300]}") from exc


def http_text(url: str, timeout: int = 20) -> str:
    req = Request(url, headers={"User-Agent": "quality-momentum/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# --------------------------------------------------------------------------
# External price history (predicted.gg has no quote feed)
# --------------------------------------------------------------------------

def stooq_closes(symbol: str) -> list[float]:
    """Daily closes from Stooq's public CSV (spy.us, brk-b.us, ...)."""
    code = symbol.lower().replace(".", "-") + ".us"
    text = http_text(f"https://stooq.com/q/d/l/?s={quote(code)}&i=d", timeout=12)
    closes = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            closes.append(float(row["Close"]))
        except (KeyError, TypeError, ValueError):
            continue
    return [c for c in closes if math.isfinite(c) and c > 0][-120:]


def yahoo_closes(symbol: str) -> list[float]:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}"
           "?range=6mo&interval=1d")
    doc = http_json(url, timeout=20)
    result = doc["chart"]["result"][0]
    raw = result["indicators"]["quote"][0]["close"]
    return [float(c) for c in raw if c and math.isfinite(float(c))][-120:]


def reference_prices() -> dict[str, float]:
    out: dict[str, float] = {}
    for pair in os.environ.get("REFERENCE_PRICES", "").split(","):
        if "=" in pair:
            sym, _, val = pair.partition("=")
            try:
                price = float(val)
            except ValueError:
                continue
            if price > 0:
                out[sym.strip().upper()] = price
    return out


def fetch_history(symbols: list[str]) -> dict[str, list[float]]:
    refs = reference_prices()
    history: dict[str, list[float]] = {}
    for sym in symbols:
        closes: list[float] = []
        for source in (yahoo_closes, stooq_closes):
            try:
                closes = source(sym)
            except (URLError, HTTPError, RuntimeError, KeyError, OSError,
                    IndexError, TypeError, ValueError):
                closes = []
            if len(closes) >= 55:
                break
        if len(closes) < 55 and sym in refs:
            closes = [refs[sym]] * 60  # flat fallback: neutral signal
        if closes:
            history[sym] = closes
        else:
            print(f"  ! no price history for {sym}; skipping it this cycle",
                  file=sys.stderr)
    return history


# --------------------------------------------------------------------------
# Signal + sizing
# --------------------------------------------------------------------------

@dataclass
class NameView:
    symbol: str
    price: float
    mom20: float        # 20-session return
    above_trend: bool   # price above 50-session mean
    ann_vol: float      # 20-session realized vol, annualized


def view(symbol: str, closes: list[float]) -> NameView:
    price = closes[-1]
    mom20 = price / closes[-21] - 1.0 if len(closes) > 21 else 0.0
    trend = statistics.fmean(closes[-50:]) if len(closes) >= 50 else price
    rets = [math.log(b / a) for a, b in zip(closes[-21:-1], closes[-20:])]
    vol = (statistics.pstdev(rets) * math.sqrt(252)) if len(rets) > 2 else 0.20
    return NameView(symbol, price, mom20, price > trend, clamp(vol, 0.06, 0.80))


def target_weights(views: list[NameView], gross_cap: float,
                   drawdown: float) -> dict[str, float]:
    """Inverse-vol, momentum-tilted weights under a gamma=10 gross budget."""
    if not views:
        return {}
    breadth = sum(v.above_trend for v in views) / len(views)
    spy = next((v for v in views if v.symbol == "SPY"), None)
    # Gross budget: ~0.35 in a normal tape, less when breadth collapses,
    # a little more only when trend and breadth agree. Drawdown cuts hard.
    gross = 0.20 + 0.25 * breadth
    if spy and (not spy.above_trend or spy.mom20 < -0.03):
        gross *= 0.55
    if drawdown > 0.05:
        gross = 0.0                      # flatten: protect the left tail
    elif drawdown > 0.03:
        gross *= 0.5
    gross = clamp(gross, 0.0, gross_cap)

    raw: dict[str, float] = {}
    for v in views:
        # Momentum tilt bounded to [0.35, 1.8]: reward strength, never
        # concentrate; below-trend names are halved, not zeroed (whipsaw).
        tilt = clamp(1.0 + 6.0 * v.mom20, 0.35, 1.80)
        if not v.above_trend:
            tilt *= 0.5
        raw[v.symbol] = UNIVERSE.get(v.symbol, 1.0) * tilt / v.ann_vol
    total = sum(raw.values())
    weights = {s: gross * r / total for s, r in raw.items()}

    # Per-name cap 8% of equity; redistribute the excess once, pro-rata.
    capped = {s: min(w, 0.08) for s, w in weights.items()}
    excess = sum(weights.values()) - sum(capped.values())
    room = {s: 0.08 - w for s, w in capped.items() if w < 0.08}
    if excess > 0 and room:
        room_total = sum(room.values())
        for s in room:
            capped[s] += min(room[s], excess * room[s] / room_total)
    # Portfolio vol guard: with ~0.6 average correlation the book vol is
    # roughly sqrt((sum w_i sigma_i)^2 * 0.6 + ...); keep the crude
    # upper bound sum(w_i sigma_i) <= 9%/yr so variance drag stays small.
    vol_bound = sum(capped[v.symbol] * v.ann_vol for v in views)
    if vol_bound > 0.09:
        scale = 0.09 / vol_bound
        capped = {s: w * scale for s, w in capped.items()}
    return capped


# --------------------------------------------------------------------------
# Bot state (sequence + peak equity survive restarts)
# --------------------------------------------------------------------------

@dataclass
class State:
    seq: int = 0
    peak_equity: float = 0.0
    orders_sent: int = 0

    @classmethod
    def load(cls) -> "State":
        try:
            doc = json.loads(STATE_PATH.read_text())
            return cls(int(doc.get("seq", 0)), float(doc.get("peak_equity", 0)),
                       int(doc.get("orders_sent", 0)))
        except (OSError, ValueError):
            return cls()

    def save(self) -> None:
        STATE_PATH.write_text(json.dumps(
            {"seq": self.seq, "peak_equity": self.peak_equity,
             "orders_sent": self.orders_sent}, indent=2) + "\n")


@dataclass
class Bot:
    base_url: str
    api_key: str
    commit8: str
    dry_run: bool
    gross_cap: float = 0.50
    state: State = field(default_factory=State.load)

    def next_id(self) -> str:
        self.state.seq += 1
        return f"mf1.{self.commit8}.{self.state.seq}"

    def account(self) -> tuple[float, dict[str, tuple[float, float | None]]]:
        acct = http_json(f"{self.base_url}/v1/account", self.api_key)
        equity = float(acct.get("equity") or acct.get("cash") or 0.0)
        pos_doc = http_json(f"{self.base_url}/v1/positions", self.api_key)
        positions: dict[str, tuple[float, float | None]] = {}
        for item in pos_doc.get("items", []):
            mark = item.get("mark_price")
            positions[str(item["symbol"]).upper()] = (
                float(item.get("qty") or 0.0),
                float(mark) if mark is not None else None)
        return equity, positions

    def send(self, order: dict[str, Any]) -> str:
        if self.dry_run:
            return "dry-run (not sent)"
        doc = http_json(f"{self.base_url}/v1/orders", self.api_key, order)
        self.state.orders_sent += 1
        inner = doc.get("order") if isinstance(doc, dict) else None
        return str((inner or {}).get("status", "accepted"))

    def cycle(self, equity: float,
              positions: dict[str, tuple[float, float | None]],
              history: dict[str, list[float]]) -> list[dict[str, Any]]:
        """One rebalance: plan orders, send them (unless dry), return them."""
        if equity <= 0:
            raise RuntimeError("equity unavailable or non-positive")
        self.state.peak_equity = max(self.state.peak_equity, equity)
        drawdown = 1.0 - equity / self.state.peak_equity
        views = [view(s, c) for s, c in history.items() if len(c) >= 55]
        weights = target_weights(views, self.gross_cap, drawdown)
        price_of = {v.symbol: v.price for v in views}
        gross = sum(weights.values())
        print(f"equity={equity:,.2f} drawdown={drawdown:.2%} "
              f"target_gross={gross:.1%} names={len(weights)} "
              f"dry_run={self.dry_run}")

        planned: list[dict[str, Any]] = []
        for sym in sorted(weights, key=lambda s: -weights[s]):
            price = price_of[sym]
            qty_held, mark = positions.get(sym, (0.0, None))
            held_value = qty_held * (mark or price)
            target_value = weights[sym] * equity
            delta = target_value - held_value
            # No-trade band: skip dust and small drift (churn earns nothing
            # under gamma=10). The 0.25%-of-equity floor is deliberately
            # below the smallest opening target so all twelve names buy
            # in session one (>=10 fills with two names to spare).
            if abs(delta) < max(0.0025 * equity, 0.25 * target_value):
                continue
            if delta > 0:
                order = {"client_order_id": self.next_id(), "symbol": sym,
                         "asset_class": "stock", "side": "buy",
                         "type": "market", "notional": f"{delta:.2f}",
                         "time_in_force": "day"}
            else:
                sell_qty = min(qty_held, abs(delta) / price)
                if sell_qty <= 0:
                    continue
                order = {"client_order_id": self.next_id(), "symbol": sym,
                         "asset_class": "stock", "side": "sell",
                         "type": "market", "qty": f"{sell_qty:.6f}",
                         "time_in_force": "day"}
            status = self.send(order)
            planned.append(order)
            size = order.get("notional") or order.get("qty")
            print(f"  {order['side']:4} {sym:6} size={size:>12} "
                  f"target={weights[sym]:.2%} id={order['client_order_id']} "
                  f"status={status}")
        # Flatten anything held that fell out of the universe/history.
        for sym, (qty_held, _mark) in positions.items():
            if sym not in weights and qty_held > 0:
                order = {"client_order_id": self.next_id(), "symbol": sym,
                         "asset_class": "stock", "side": "sell",
                         "type": "market", "qty": f"{qty_held:.6f}",
                         "time_in_force": "day"}
                print(f"  sell {sym:6} size={order['qty']:>12} (exit) "
                      f"id={order['client_order_id']} status={self.send(order)}")
                planned.append(order)
        self.state.save()
        if not planned:
            print("  inside no-trade bands; holding")
        return planned


def market_open(now: datetime | None = None) -> bool:
    now = now or datetime.now(ET)
    return now.weekday() < 5 and dtime(9, 30) <= now.time() < dtime(16, 0)


# --------------------------------------------------------------------------
# Offline self-test with deterministic synthetic histories
# --------------------------------------------------------------------------

def mock_history() -> dict[str, list[float]]:
    seeds = {"SPY": (600.0, 0.0006, 0.008), "QQQ": (520.0, 0.0008, 0.010),
             "AAPL": (260.0, 0.0005, 0.011), "MSFT": (510.0, 0.0004, 0.010),
             "NVDA": (180.0, 0.0012, 0.022), "AMZN": (230.0, 0.0006, 0.013),
             "GOOGL": (310.0, 0.0007, 0.012), "META": (660.0, 0.0003, 0.016),
             "AVGO": (350.0, 0.0009, 0.018), "JPM": (300.0, 0.0005, 0.010),
             "XOM": (120.0, 0.0001, 0.009), "COST": (920.0, 0.0004, 0.009)}
    history = {}
    for i, (sym, (start, drift, vol)) in enumerate(seeds.items()):
        price, closes = start, []
        for day in range(90):
            wave = math.sin((day + 1) * (i + 3) * 0.7) * vol
            price *= math.exp(drift + wave * 0.35)
            closes.append(round(price, 2))
        history[sym] = closes
    return history


def run_mock() -> int:
    global STATE_PATH
    STATE_PATH = Path("/tmp/quality-momentum-mock-state.json")
    bot = Bot("https://api.predicted.gg", "mock", "deadbeef", dry_run=True)
    bot.state = State()  # never touch the real state file in tests
    history = mock_history()
    orders = bot.cycle(100_000.0, {}, history)
    assert len(orders) >= 10, f"opening fills would be {len(orders)} (<10)"
    assert all(re.fullmatch(r"mf1\.[0-9a-f]{8}\.\d+", o["client_order_id"])
               for o in orders), "untagged order"
    assert all(o["asset_class"] == "stock" and o["time_in_force"] == "day"
               for o in orders), "wrong asset class / tif"
    gross = sum(float(o["notional"]) for o in orders) / 100_000.0
    assert 0.10 < gross <= 0.50, f"gross {gross:.1%} outside gamma=10 budget"
    assert max(float(o["notional"]) for o in orders) <= 0.08 * 100_000 + 0.01
    # Second cycle at target weights must be a no-op (no churn).
    held = {o["symbol"]: (float(o["notional"]) / history[o["symbol"]][-1],
                           history[o["symbol"]][-1]) for o in orders}
    again = bot.cycle(100_000.0, held, history)
    assert again == [], f"rebalance churned: {again}"
    # Drawdown guard: 6% below peak flattens the book.
    bot.state.peak_equity = 100_000.0
    exits = bot.cycle(94_000.0, held, history)
    assert exits and all(o["side"] == "sell" for o in exits), "no flatten"
    print(f"MOCK OK: opening_orders={len(orders)} gross={gross:.1%} "
          f"tagged=100% churn_orders=0 drawdown_exits={len(exits)}")
    return 0


# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mock", action="store_true",
                        help="offline self-test with synthetic prices")
    parser.add_argument("--once", action="store_true", help="one cycle, exit")
    args = parser.parse_args()
    if args.mock:
        return run_mock()

    dry_run = os.environ.get("DRY_RUN", "1") != "0"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if not dry_run:
            print("RACE_COMMIT8 must be 8 hex chars for live orders",
                  file=sys.stderr)
            return 2
        commit8 = "00000000"
        print("! RACE_COMMIT8 unset; dry-run ids use 00000000 placeholder")
    base = (os.environ.get("PREDICTED_API_URL", "").strip()
            or os.environ.get("CT_API_URL", "").strip()
            or "https://api.predicted.gg").rstrip("/")
    bot = Bot(base, api_key, commit8, dry_run,
              gross_cap=clamp(float(os.environ.get("GROSS_CAP", "0.50")),
                              0.05, 0.80))
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "900")))
    once = args.once or os.environ.get("ONCE") == "1"
    print(f"Quality Momentum bot: dry_run={dry_run} commit8={commit8} "
          f"gross_cap={bot.gross_cap:.0%} symbols={','.join(UNIVERSE)}")
    while True:
        try:
            if market_open() or os.environ.get("FORCE") == "1" or dry_run:
                equity, positions = bot.account()
                bot.cycle(equity, positions, fetch_history(list(UNIVERSE)))
            else:
                print(f"{datetime.now(ET):%H:%M} ET outside NYSE hours; waiting")
        except Exception as exc:  # keep the loop alive across sessions
            print(f"cycle error: {exc}", file=sys.stderr)
        if once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
