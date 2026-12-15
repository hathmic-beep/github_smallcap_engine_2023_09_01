import os
import sys

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import numpy as np
import pandas as pd
from upstox_smallcap_engine import (
    build_features,
    calc_buy_charges,
    calc_sell_charges,
    run_upstox_paper_step,
)


def _make_synthetic_bars(n_days: int = 320, start: str = "2022-07-01") -> dict[str, pd.DataFrame]:
    dates = pd.bdate_range(start=start, periods=n_days)
    rng = np.random.default_rng(42)
    bars = {}
    for i in range(35):
        sym = f"STOCK{i:02d}"
        drift = 0.0012 if i < 10 else 0.0002
        rets = rng.normal(drift, 0.015, size=n_days)
        close = 500.0 * np.cumprod(1.0 + rets)
        high = close * 1.015
        low = close * 0.985
        vol = np.full(n_days, 250_000.0)
        bars[sym] = pd.DataFrame(
            {"Open": close, "High": high, "Low": low, "Close": close, "Volume": vol},
            index=dates,
        )
    return bars


def test_charges_positive():
    assert calc_buy_charges(100_000.0) > 0
    assert calc_sell_charges(100_000.0) > calc_buy_charges(100_000.0)


def test_engine_runs_from_2023_09_01():
    bars = _make_synthetic_bars(n_days=340, start="2022-07-01")
    enriched = build_features(bars)
    token_map = {s: f"NSE_EQ|INE00000{i:04d}" for i, s in enumerate(bars)}
    sector_map = {s: f"Sector{i % 5}" for i, s in enumerate(bars)}

    ledger = {
        "starting_capital": 30_000_000.0,
        "backtest_start_date": "2023-09-01",
        "cash_balance": 30_000_000.0,
        "open_book": {},
        "closed_trades": [],
        "nav_history": [],
        "order_audit": [],
        "cooldown_until": {},
        "cumulative_turnover": 0.0,
        "cumulative_charges": 0.0,
        "cumulative_liquid_yield": 0.0,
        "circuit_holds": 0,
        "last_run_date": None,
    }

    updated = run_upstox_paper_step(ledger, enriched, token_map, sector_map)
    assert len(updated["nav_history"]) > 0
    assert updated["nav_history"][0]["Date"] >= "2023-09-01"
    assert updated["cash_balance"] >= 0
