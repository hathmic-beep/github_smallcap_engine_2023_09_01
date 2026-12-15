import gzip
import io
import json
import os
import tempfile
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

warnings.filterwarnings("ignore")

# ==========================================
# UPSTOX SMALLCAP ENGINE CONFIG (₹3 CRORE)
# ==========================================
IST = timezone(timedelta(hours=5, minutes=30))

STARTING_CAPITAL = float(os.getenv("STARTING_CAPITAL", "30000000.0"))
BACKTEST_START_DATE = os.getenv("BACKTEST_START_DATE", "2023-09-01").strip()
WARMUP_CALENDAR_DAYS = 430  # ~260+ trading days before BACKTEST_START_DATE

MAX_HOLDINGS = 20
SINGLE_STOCK_CAP = 0.06
MAX_SECTOR_POSITIONS = 5
COOLDOWN_DAYS = 30

# Graduated breadth thresholds
BREADTH_FLOOR_LOW = 0.40
BREADTH_FLOOR_HIGH = 0.55

# ATR trailing stop bounds
ATR_STOP_MULT = 4.0
TRAIL_STOP_MIN = 0.15
TRAIL_STOP_MAX = 0.28
DEFAULT_TRAIL_STOP = 0.25

# Idle cash annualized yield (e.g., Liquid ETF / overnight proxy)
LIQUID_CASH_ANNUAL_YIELD = float(os.getenv("LIQUID_CASH_ANNUAL_YIELD", "0.06"))

# Indian Equity Delivery Charges (Upstox / NSE)
STT_RATE = 0.0010              # 0.10% on buy & sell
STAMP_DUTY_BUY = 0.00015       # 0.015% on buy only
EXCHANGE_TXN_RATE = 0.0000297  # NSE cash equity ~0.00297%
SEBI_TURNOVER_RATE = 0.000001  # ₹10 per crore (0.0001%)
GST_RATE = 0.18                # 18% GST on exchange + SEBI fees (zero brokerage delivery)
DP_CHARGE_SELL = 15.34 * 1.18  # ₹15.34 + 18% GST per scrip sold
SLIPPAGE_RATE = 0.0015         # 15 bps estimated impact/slippage per leg
LIMIT_BUFFER_PCT = 0.005       # 0.5% marketable limit protection

UPSTOX_ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
USE_SANDBOX = os.getenv("UPSTOX_SANDBOX", "true").lower() == "true"
PLACE_SANDBOX_ORDERS = os.getenv("PLACE_SANDBOX_ORDERS", "false").lower() == "true"
MAX_FETCH_WORKERS = int(os.getenv("MAX_FETCH_WORKERS", "6"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

UPSTOX_HIST_V3_BASE = "https://api.upstox.com/v3/historical-candle"
UPSTOX_ORDER_V3_URL = "https://api-hft.upstox.com/v3/order/place"
NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.csv.gz"
NSE_SMALLCAP250_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftysmallcap250list.csv"

UNIVERSES_DIR = "universes"
LOCAL_UNIVERSE_CSV = "ind_niftysmallcap250list.csv"
LEDGER_FILE = "upstox_paper_ledger.json"
REPORT_DIR = "upstox_reports"
os.makedirs(REPORT_DIR, exist_ok=True)


def atomic_write_text(filepath: str, content: str) -> None:
    parent = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def atomic_write_json(filepath: str, payload: dict) -> None:
    atomic_write_text(filepath, json.dumps(payload, indent=2))


def calc_buy_charges(gross_val: float) -> float:
    stt = gross_val * STT_RATE
    stamp = gross_val * STAMP_DUTY_BUY
    exch = gross_val * EXCHANGE_TXN_RATE
    sebi = gross_val * SEBI_TURNOVER_RATE
    gst = (exch + sebi) * GST_RATE
    slip = gross_val * SLIPPAGE_RATE
    return round(stt + stamp + exch + sebi + gst + slip, 2)


def calc_sell_charges(gross_val: float) -> float:
    stt = gross_val * STT_RATE
    exch = gross_val * EXCHANGE_TXN_RATE
    sebi = gross_val * SEBI_TURNOVER_RATE
    gst = (exch + sebi) * GST_RATE
    slip = gross_val * SLIPPAGE_RATE
    return round(stt + exch + sebi + gst + DP_CHARGE_SELL + slip, 2)


def send_telegram_alert(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as exc:
        print(f"[Telegram] Warning: failed to send alert: {exc}")


def _fetch_nse_archive_universe() -> tuple[list[str], dict[str, str]]:
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.niftyindices.com/"}
    resp = requests.get(NSE_SMALLCAP250_URL, headers=headers, timeout=15)
    resp.raise_for_status()
    nse_df = pd.read_csv(io.StringIO(resp.text), encoding="utf-8-sig")
    nse_cols = {c.lower().strip(): c for c in nse_df.columns}
    sym_col = nse_cols.get("symbol") or nse_cols.get("tradingsymbol") or nse_cols.get("trading_symbol")
    if not sym_col:
        raise KeyError(f"Missing Symbol column in NSE archive CSV. Columns: {list(nse_df.columns)}")
    ind_col = nse_cols.get("industry") or nse_cols.get("sector")

    nse_df["_sym"] = nse_df[sym_col].astype(str).str.strip().str.upper()
    nse_df = nse_df[(nse_df["_sym"].str.len() > 0) & (nse_df["_sym"] != "NAN")].drop_duplicates(subset=["_sym"])
    symbols = nse_df["_sym"].tolist()

    sector_map: dict[str, str] = {}
    if ind_col:
        for _, r in nse_df.iterrows():
            sec = str(r.get(ind_col, "")).strip()
            sector_map[r["_sym"]] = sec if sec and sec.lower() != "nan" else "Diversified"
    else:
        sector_map = {s: "Diversified" for s in symbols}

    return symbols, sector_map


def _resolve_symbols_from_isin_master(isins: list[str]) -> dict[str, str]:
    """Maps ISIN codes to NSE cash equity trading symbols via Upstox NSE instrument master."""
    if not isins:
        return {}
    try:
        resp = requests.get(NSE_INSTRUMENTS_URL, timeout=30)
        resp.raise_for_status()
        with gzip.GzipFile(fileobj=io.BytesIO(resp.content)) as gz:
            idf = pd.read_csv(gz, low_memory=False)
        cols_lower = {c.lower().strip(): c for c in idf.columns}
        isin_col = cols_lower.get("isin")
        sym_col = cols_lower.get("tradingsymbol") or cols_lower.get("trading_symbol") or cols_lower.get("symbol")
        if not isin_col or not sym_col:
            return {}

        seg_col = cols_lower.get("segment")
        itype_col = cols_lower.get("instrument_type")
        sub = idf.copy()
        if seg_col:
            eq_mask = sub[seg_col].astype(str).str.upper().isin(["NSE_EQ", "NSE"])
            if eq_mask.any():
                sub = sub[eq_mask]
        if itype_col:
            t_mask = sub[itype_col].astype(str).str.upper().isin(["EQ", "EQUITY"])
            if t_mask.any():
                sub = sub[t_mask]

        clean = sub[[isin_col, sym_col]].dropna().copy()
        clean[isin_col] = clean[isin_col].astype(str).str.strip().str.upper()
        clean[sym_col] = clean[sym_col].astype(str).str.strip().str.upper()
        clean = clean[
            (clean[isin_col] != "")
            & (clean[isin_col] != "NAN")
            & (clean[sym_col] != "")
            & (clean[sym_col] != "NAN")
        ]
        return clean.drop_duplicates(subset=[isin_col]).set_index(isin_col)[sym_col].to_dict()
    except Exception as exc:
        print(f"[Universe] Warning resolving ISINs: {exc}")
        return {}


def _parse_universe_csv(csv_path: str) -> tuple[list[str], dict[str, str]]:
    df = pd.read_csv(csv_path, encoding="utf-8-sig")
    cols_lower = {c.lower().strip(): c for c in df.columns}
    sym_col = cols_lower.get("symbol") or cols_lower.get("tradingsymbol") or cols_lower.get("trading_symbol")
    isin_col = cols_lower.get("isin")
    ind_col = cols_lower.get("industry") or cols_lower.get("sector") or cols_lower.get("rating / industry")

    if not sym_col and not isin_col:
        return [], {}

    if sym_col:
        df["_sym"] = df[sym_col].astype(str).str.strip().str.upper()
    else:
        isin_list = df[isin_col].dropna().astype(str).str.strip().str.upper().tolist()
        isin_to_sym = _resolve_symbols_from_isin_master(isin_list)
        df["_sym"] = df[isin_col].astype(str).str.strip().str.upper().map(isin_to_sym).fillna("")

    df = df[(df["_sym"].str.len() > 0) & (df["_sym"] != "NAN")].drop_duplicates(subset=["_sym"])
    symbols = df["_sym"].tolist()
    sector_map: dict[str, str] = {}
    if ind_col:
        for _, r in df.iterrows():
            sec = str(r.get(ind_col, "")).strip()
            sector_map[r["_sym"]] = sec if sec and sec.lower() != "nan" else "Diversified"
    else:
        sector_map = {s: "Diversified" for s in symbols}
    return symbols, sector_map


def load_dated_universes() -> tuple[list[tuple[str, list[str], dict[str, str]]], list[str], dict[str, str]]:
    """
    Returns:
      - snapshots: sorted list of (effective_date_str, symbols, sector_map) from universes/*.csv
      - all_symbols: union of all constituent symbols across snapshots + default CSV/NSE archive
      - default_sectors: fallback sector map
    """
    snapshots: list[tuple[str, list[str], dict[str, str]]] = []
    if os.path.isdir(UNIVERSES_DIR):
        dated_files = []
        for fname in sorted(os.listdir(UNIVERSES_DIR)):
            if not fname.lower().endswith(".csv"):
                continue
            stem = os.path.splitext(fname)[0]
            # Extract YYYY-MM or YYYY-MM-DD prefix if present
            date_part = stem.split("_")[-1]
            try:
                parsed_dt = pd.to_datetime(date_part)
                dated_files.append((parsed_dt.strftime("%Y-%m-%d"), os.path.join(UNIVERSES_DIR, fname)))
            except Exception:
                continue
        for eff_str, fpath in sorted(dated_files, key=lambda x: x[0]):
            syms, smap = _parse_universe_csv(fpath)
            if syms:
                snapshots.append((eff_str, syms, smap))
                print(f"[Universe Snapshot] Loaded {len(syms)} symbols effective {eff_str} from {fpath}.")

    base_syms, base_sectors = load_smallcap_universe()
    union_syms = list(dict.fromkeys(base_syms + [s for _, sl, _ in snapshots for s in sl]))
    merged_sectors = dict(base_sectors)
    for _, _, smap in snapshots:
        merged_sectors.update(smap)
    return snapshots, union_syms, merged_sectors


def get_universe_for_date(
    dt_str: str,
    snapshots: list[tuple[str, list[str], dict[str, str]]],
    fallback_syms: list[str],
    fallback_sectors: dict[str, str],
) -> tuple[set[str], dict[str, str]]:
    active_syms = fallback_syms
    active_sectors = fallback_sectors
    for eff_date, sl, smap in snapshots:
        if eff_date <= dt_str:
            active_syms = sl
            active_sectors = {**active_sectors, **smap}
        else:
            break
    return set(active_syms), active_sectors


def load_smallcap_universe() -> tuple[list[str], dict[str, str]]:
    """Loads Nifty Smallcap 250 symbols (or resolves via ISIN) with safe fallback to NSE archive."""
    if os.path.exists(LOCAL_UNIVERSE_CSV):
        symbols, sector_map = _parse_universe_csv(LOCAL_UNIVERSE_CSV)
        if symbols:
            print(f"[Universe] Loaded {len(symbols)} symbols from {LOCAL_UNIVERSE_CSV}.")
            return symbols, sector_map
        print(f"[Universe] Could not resolve symbols from {LOCAL_UNIVERSE_CSV}; falling back to NSE archive.")

    symbols, sector_map = _fetch_nse_archive_universe()
    if not symbols:
        raise ValueError("No valid trading symbols found in NSE archive.")
    print(f"[Universe] Loaded {len(symbols)} symbols from NSE archive.")
    return symbols, sector_map


def map_upstox_equity_tokens(symbols: list[str]) -> dict[str, str]:
    """Maps NSE cash trading symbols to Upstox instrument_key (e.g. 'NSE_EQ|INE...')."""
    print("[Instruments] Downloading Upstox NSE instrument master...")
    resp = requests.get(NSE_INSTRUMENTS_URL, timeout=30)
    resp.raise_for_status()
    with gzip.GzipFile(fileobj=io.BytesIO(resp.content)) as gz:
        idf = pd.read_csv(gz, low_memory=False)

    cols_lower = {c.lower(): c for c in idf.columns}
    seg_col = cols_lower.get("segment")
    exch_col = cols_lower.get("exchange")
    itype_col = cols_lower.get("instrument_type")
    symbol_col = cols_lower.get("tradingsymbol") or cols_lower.get("trading_symbol")
    key_col = cols_lower.get("instrument_key") or cols_lower.get("instrument_token")

    if not symbol_col or not key_col:
        raise KeyError(f"Missing symbol/key columns in NSE instruments CSV. Available: {list(idf.columns)}")

    mask = pd.Series(True, index=idf.index)
    if seg_col and itype_col:
        mask = idf[seg_col].astype(str).str.upper().isin(["NSE_EQ", "NSE"]) & (
            idf[itype_col].astype(str).str.upper().isin(["EQ", "EQUITY"])
        )
    elif seg_col:
        mask = idf[seg_col].astype(str).str.upper().isin(["NSE_EQ", "NSE"])
    elif exch_col and itype_col:
        mask = idf[exch_col].astype(str).str.upper().isin(["NSE_EQ", "NSE"]) & (
            idf[itype_col].astype(str).str.upper().isin(["EQ", "EQUITY"])
        )
    elif exch_col:
        mask = idf[exch_col].astype(str).str.upper().isin(["NSE_EQ", "NSE"])

    eq_df = idf[mask].copy()
    eq_df[symbol_col] = eq_df[symbol_col].astype(str).str.strip().str.upper()

    mapping = (
        eq_df[eq_df[symbol_col].isin(set(symbols))]
        .drop_duplicates(subset=[symbol_col])
        .set_index(symbol_col)[key_col]
        .to_dict()
    )
    print(f"[Instruments] Mapped {len(mapping)} / {len(symbols)} symbols to Upstox instrument keys.")
    return mapping


def _fetch_single_symbol_candles(
    sym: str,
    inst_key: str,
    from_date: str,
    to_date: str,
    headers: dict,
    max_retries: int = 3,
) -> tuple[str, pd.DataFrame | None]:
    encoded_key = requests.utils.quote(inst_key, safe="")
    url = f"{UPSTOX_HIST_V3_BASE}/{encoded_key}/days/1/{to_date}/{from_date}"

    for attempt in range(max_retries):
        try:
            r = requests.get(url, headers=headers, timeout=15)
            if r.status_code == 429:
                time.sleep(1.5 * (2 ** attempt))
                continue
            if r.status_code != 200:
                return sym, None

            raw_candles = r.json().get("data", {}).get("candles", [])
            if len(raw_candles) < 260:
                return sym, None

            rows = []
            for c in raw_candles:
                if len(c) >= 6:
                    rows.append({
                        "Date": pd.to_datetime(c[0]).tz_localize(None).normalize(),
                        "Open": float(c[1]),
                        "High": float(c[2]),
                        "Low": float(c[3]),
                        "Close": float(c[4]),
                        "Volume": float(c[5]),
                    })
            df = pd.DataFrame(rows).dropna(subset=["Close", "Volume"])
            if len(df) < 260:
                return sym, None
            df = df.drop_duplicates(subset=["Date"]).sort_values("Date").set_index("Date")
            return sym, df
        except Exception:
            if attempt < max_retries - 1:
                time.sleep(0.8 * (2 ** attempt))
    return sym, None


def fetch_upstox_daily_candles(
    token_map: dict[str, str],
    access_token: str,
    start_date_str: str = BACKTEST_START_DATE,
) -> dict[str, pd.DataFrame]:
    """Concurrently fetches daily OHLCV candles from Upstox Historical Candle V3 API."""
    if not access_token:
        raise RuntimeError(
            "UPSTOX_ACCESS_TOKEN is missing. Provide it via workflow_dispatch input or GitHub Secrets."
        )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    now_ist = datetime.now(IST)
    to_date = now_ist.strftime("%Y-%m-%d")

    start_ts = pd.to_datetime(start_date_str)
    from_ts = start_ts - timedelta(days=WARMUP_CALENDAR_DAYS)
    from_date = from_ts.strftime("%Y-%m-%d")

    print(f"[Upstox V3 Data] Fetching daily candles from {from_date} to {to_date} (workers={MAX_FETCH_WORKERS})...")
    candles_by_sym: dict[str, pd.DataFrame] = {}

    with ThreadPoolExecutor(max_workers=MAX_FETCH_WORKERS) as pool:
        futures = [
            pool.submit(_fetch_single_symbol_candles, sym, inst_key, from_date, to_date, headers)
            for sym, inst_key in token_map.items()
        ]
        for fut in as_completed(futures):
            sym, df = fut.result()
            if df is not None:
                candles_by_sym[sym] = df

    print(f"[Upstox V3 Data] Built indicator-ready histories for {len(candles_by_sym)} symbols.")
    return candles_by_sym


def send_upstox_order_v3(
    access_token: str,
    instrument_token: str,
    side: str,
    qty: int,
    ref_price: float,
    dry_run: bool = True,
) -> dict:
    """Places or logs a marketable LIMIT delivery order on Upstox V3."""
    if side == "BUY":
        limit_px = round(ref_price * (1.0 + LIMIT_BUFFER_PCT), 2)
    else:
        limit_px = round(max(0.05, ref_price * (1.0 - LIMIT_BUFFER_PCT)), 2)

    payload = {
        "quantity": int(qty),
        "product": "D",
        "validity": "DAY",
        "price": limit_px,
        "tag": "smallcap_multibagger",
        "instrument_token": instrument_token,
        "order_type": "LIMIT",
        "transaction_type": side,
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
        "slice": True,
    }
    if dry_run or not access_token:
        return {"mode": "DRY_RUN", "accepted": True, "payload": payload}

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if USE_SANDBOX:
        headers["X-Sandbox"] = "true"

    try:
        resp = requests.post(UPSTOX_ORDER_V3_URL, json=payload, headers=headers, timeout=15)
        body = resp.json() if resp.content else {}
        accepted = resp.status_code in (200, 201) and body.get("status") != "error"
        return {
            "mode": "SANDBOX_LIVE" if USE_SANDBOX else "LIVE",
            "accepted": accepted,
            "status": resp.status_code,
            "response": body,
            "payload": payload,
        }
    except Exception as exc:
        return {
            "mode": "SANDBOX_LIVE" if USE_SANDBOX else "LIVE",
            "accepted": False,
            "error": str(exc),
            "payload": payload,
        }


def build_features(bars: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    enriched = {}
    for sym, df in bars.items():
        d = df.copy()
        d["daily_ret"] = d["Close"].pct_change()
        d["dma_50"] = d["Close"].rolling(50).mean()
        d["dma_100"] = d["Close"].rolling(100).mean()
        d["dma_200"] = d["Close"].rolling(200).mean()

        mom_12m_1m = (d["Close"].shift(21) / d["Close"].shift(252)) - 1.0
        vol_60d = d["daily_ret"].rolling(60).std() * np.sqrt(252)
        d["adj_mom"] = mom_12m_1m / vol_60d.replace(0, np.nan)

        d["trend_score"] = (d["Close"] > d["dma_50"]).astype(float).rolling(126).mean()

        up_vol = np.where(d["Close"] > d["Close"].shift(1), d["Volume"], 0.0)
        dn_vol = np.where(d["Close"] < d["Close"].shift(1), d["Volume"], 0.0)
        vol_ratio = (
            pd.Series(up_vol, index=d.index).rolling(60).mean()
            / pd.Series(dn_vol, index=d.index).rolling(60).mean().replace(0, np.nan)
        )
        high_52w = d["High"].rolling(252).max()
        d["flow_score"] = vol_ratio.clip(0, 5) * (d["Close"] / high_52w.replace(0, np.nan))

        prev_close = d["Close"].shift(1)
        tr = pd.concat(
            [
                d["High"] - d["Low"],
                (d["High"] - prev_close).abs(),
                (d["Low"] - prev_close).abs(),
            ],
            axis=1,
        ).max(axis=1)
        atr_20 = tr.rolling(20).mean()
        atr_pct = (atr_20 / d["Close"].replace(0, np.nan)).fillna(DEFAULT_TRAIL_STOP / ATR_STOP_MULT)
        d["trail_stop_pct"] = (atr_pct * ATR_STOP_MULT).clip(lower=TRAIL_STOP_MIN, upper=TRAIL_STOP_MAX)

        d["adtv_20d"] = (d["Close"] * d["Volume"]).rolling(20).mean()
        d["circuit_lock"] = (d["High"] == d["Low"]) | (d["Volume"] == 0)
        d["vol_20d"] = d["daily_ret"].rolling(20).std() * np.sqrt(252)
        enriched[sym] = d
    return enriched


def load_ledger() -> dict:
    if not os.path.exists(LEDGER_FILE):
        return {
            "starting_capital": STARTING_CAPITAL,
            "backtest_start_date": BACKTEST_START_DATE,
            "cash_balance": STARTING_CAPITAL,
            "open_book": {},
            "closed_trades": [],
            "nav_history": [],
            "order_audit": [],
            "rebalance_log": [],
            "cooldown_until": {},
            "cumulative_turnover": 0.0,
            "cumulative_charges": 0.0,
            "cumulative_liquid_yield": 0.0,
            "circuit_holds": 0,
            "last_run_date": None,
        }
    with open(LEDGER_FILE, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    data.setdefault("cooldown_until", {})
    data.setdefault("rebalance_log", [])
    data.setdefault("cumulative_charges", 0.0)
    data.setdefault("cumulative_liquid_yield", 0.0)
    return data


def save_ledger(ledger: dict) -> None:
    atomic_write_json(LEDGER_FILE, ledger)


def run_upstox_paper_step(
    ledger: dict,
    enriched: dict[str, pd.DataFrame],
    token_map: dict[str, str],
    sector_map: dict[str, str],
    snapshots: list[tuple[str, list[str], dict[str, str]]] | None = None,
) -> dict:
    snapshots = snapshots or []
    fallback_syms = list(enriched.keys())

    all_days = sorted(list(set().union(*(df.index for df in enriched.values()))))
    if not all_days:
        raise ValueError("No trading days found in Upstox candle data.")

    start_dt = pd.to_datetime(ledger.get("backtest_start_date") or BACKTEST_START_DATE)
    trading_days = [dt for dt in all_days if dt >= start_dt]
    if not trading_days:
        raise ValueError(f"No trading days on or after {start_dt.strftime('%Y-%m-%d')}.")

    day_series = pd.Series(trading_days, index=trading_days)
    month_ends = set(day_series.groupby(day_series.index.to_period("M")).last().values)

    mid_month_days = set()
    for _, grp in day_series.groupby(day_series.index.to_period("M")):
        after_15 = [d for d in grp.values if pd.Timestamp(d).day >= 15]
        if after_15:
            mid_month_days.add(after_15[0])

    last_date = pd.to_datetime(ledger["last_run_date"]) if ledger.get("last_run_date") else None
    pending_days = [dt for dt in trading_days if last_date is None or dt > last_date]

    if not pending_days:
        print(f"[Engine] Already current through {last_date.strftime('%Y-%m-%d')}.")
        return ledger

    cash = float(ledger["cash_balance"])
    book = dict(ledger["open_book"])
    closed = list(ledger["closed_trades"])
    nav_hist = list(ledger["nav_history"])
    order_audit = list(ledger.get("order_audit", []))
    rebalance_log = list(ledger.get("rebalance_log", []))
    cooldown_until = dict(ledger.get("cooldown_until", {}))
    turnover = float(ledger.get("cumulative_turnover", 0.0))
    total_charges = float(ledger.get("cumulative_charges", 0.0))
    total_liquid_yield = float(ledger.get("cumulative_liquid_yield", 0.0))
    circuit_holds = int(ledger.get("circuit_holds", 0))

    dry_run = not PLACE_SANDBOX_ORDERS
    alerts_to_send: list[str] = []
    prev_dt: pd.Timestamp | None = last_date

    for dt in pending_days:
        dt_str = dt.strftime("%Y-%m-%d")
        is_rebalance_day = dt in month_ends
        is_midmonth_day = (dt in mid_month_days) and not is_rebalance_day

        active_universe_set, day_sectors = get_universe_for_date(
            dt_str, snapshots, fallback_syms, sector_map
        )

        if prev_dt is not None and LIQUID_CASH_ANNUAL_YIELD > 0 and cash > 0:
            cal_days = max(1, (dt - prev_dt).days)
            daily_yield = cash * LIQUID_CASH_ANNUAL_YIELD * (cal_days / 365.25)
            cash += daily_yield
            total_liquid_yield += daily_yield
        prev_dt = dt

        above_200 = 0
        eligible_200 = 0
        for sym, df in enriched.items():
            if sym not in active_universe_set:
                continue
            if dt in df.index:
                row = df.loc[dt]
                if pd.notna(row["dma_200"]):
                    eligible_200 += 1
                    if row["Close"] > row["dma_200"]:
                        above_200 += 1
        breadth = (above_200 / eligible_200) if eligible_200 > 0 else 0.0

        # Flag stale/delisted positions missing candles or token mapping
        for sym, pos in book.items():
            df = enriched.get(sym)
            has_bar = df is not None and dt in df.index
            has_token = bool(token_map.get(sym) or pos.get("instrument_key"))
            if not has_bar or not has_token:
                pos.setdefault("stale_since", dt_str)
            elif "stale_since" in pos:
                pos.pop("stale_since", None)

        # 1. Daily ATR-based Trailing Stop Exits
        exits_today = []
        for sym, pos in list(book.items()):
            df = enriched.get(sym)
            if df is None or dt not in df.index:
                continue
            row = df.loc[dt]
            px = float(row["Close"])
            prev_px = float(pos.get("last_px", px))

            if prev_px > 0 and (px / prev_px) < 0.58:
                split_ratio = round(prev_px / px)
                if split_ratio >= 2:
                    pos["shares"] = int(pos["shares"] * split_ratio)
                    pos["buy_px"] = round(pos["buy_px"] / split_ratio, 4)
                    pos["high_watermark"] = round(pos["high_watermark"] / split_ratio, 4)
                    print(f"[CorpAction] Adjusted {sym} on {dt_str} for ~1:{split_ratio} split.")

            pos["last_px"] = px
            pos["high_watermark"] = max(float(pos["high_watermark"]), px)

            stop_pct = float(pos.get("trail_stop_pct") or row.get("trail_stop_pct") or DEFAULT_TRAIL_STOP)
            pos["trail_stop_pct"] = round(stop_pct, 4)
            stop_level = float(pos["high_watermark"]) * (1.0 - stop_pct)

            if px <= stop_level:
                if bool(row["circuit_lock"]):
                    circuit_holds += 1
                else:
                    exits_today.append((sym, px, f"ATR Trail Stop ({stop_pct*100:.1f}%)"))

        for sym, exit_px, reason in exits_today:
            pos = book[sym]
            inst_key = token_map.get(sym, pos.get("instrument_key", ""))
            res = {"mode": "NO_TOKEN", "accepted": True}
            if inst_key:
                res = send_upstox_order_v3(
                    UPSTOX_ACCESS_TOKEN, inst_key, "SELL", pos["shares"], exit_px, dry_run=dry_run
                )
                order_audit.append({"Date": dt_str, "Symbol": sym, "Side": "SELL", "Shares": pos["shares"], "Audit": res})

            if not res.get("accepted", False):
                print(f"[Order Rejected] SELL {sym} on {dt_str}: {res}")
                continue

            book.pop(sym)
            gross_val = pos["shares"] * exit_px
            charges = calc_sell_charges(gross_val)
            net_val = gross_val - charges
            cash += net_val
            turnover += gross_val
            total_charges += charges
            net_pnl = net_val - pos["total_cost"]
            mult = net_val / pos["total_cost"]

            cooldown_until[sym] = (dt + timedelta(days=COOLDOWN_DAYS)).strftime("%Y-%m-%d")
            closed.append({
                "Ticker": sym,
                "Sector": pos.get("sector", day_sectors.get(sym, "Diversified")),
                "BuyDate": pos["buy_date"],
                "SellDate": dt_str,
                "DaysHeld": (dt - pd.to_datetime(pos["buy_date"])).days,
                "BuyPx": round(pos["buy_px"], 2),
                "SellPx": round(exit_px, 2),
                "NetPnL": round(net_pnl, 2),
                "Charges": charges,
                "ReturnPct": round((mult - 1.0) * 100, 2),
                "Multiple": round(mult, 2),
                "Reason": reason,
            })
            alerts_to_send.append(
                f"🔴 <b>SELL {sym}</b> ({dt_str}) @ ₹{exit_px:,.2f} | Net P&L: ₹{net_pnl:,.0f} ({(mult-1)*100:+.1f}%) | {reason}"
            )

        # 2. Month-end Rebalance OR Mid-month Replacement Check
        if is_rebalance_day or is_midmonth_day:
            years_since_2023 = max(0, dt.year - 2023)
            adtv_cutoff = 30_000_000 * (1.18 ** years_since_2023)

            scored = []
            for sym, df in enriched.items():
                if sym not in active_universe_set:
                    continue
                if dt not in df.index:
                    continue
                row = df.loc[dt]
                if (
                    pd.notna(row["adj_mom"])
                    and pd.notna(row["trend_score"])
                    and pd.notna(row["flow_score"])
                    and pd.notna(row["dma_200"])
                    and row["adtv_20d"] >= adtv_cutoff
                    and not bool(row["circuit_lock"])
                ):
                    scored.append({
                        "sym": sym,
                        "sector": day_sectors.get(sym, "Diversified"),
                        "px": float(row["Close"]),
                        "dma_100": float(row["dma_100"]),
                        "dma_200": float(row["dma_200"]),
                        "adj_mom": float(row["adj_mom"]),
                        "trend_score": float(row["trend_score"]),
                        "flow_score": float(row["flow_score"]),
                        "trail_stop_pct": float(row["trail_stop_pct"]),
                        "vol_20d": float(row["vol_20d"]) if pd.notna(row["vol_20d"]) else 0.35,
                        "adtv_20d": float(row["adtv_20d"]),
                    })

            rebalance_sells = []
            rebalance_buys = []
            exposure_scale = 0.0

            if len(scored) >= 30:
                sdf = pd.DataFrame(scored)
                sdf["r_mom"] = sdf["adj_mom"].rank(pct=True)
                sdf["r_trd"] = sdf["trend_score"].rank(pct=True)
                sdf["r_flw"] = sdf["flow_score"].rank(pct=True)
                sdf["alpha_score"] = 0.45 * sdf["r_mom"] + 0.30 * sdf["r_trd"] + 0.25 * sdf["r_flw"]
                sdf["rank_pct"] = sdf["alpha_score"].rank(pct=True)
                rank_lookup = sdf.set_index("sym").to_dict("index")

                if is_rebalance_day:
                    for sym in list(book.keys()):
                        pos = book[sym]
                        meta = rank_lookup.get(sym)
                        df = enriched.get(sym)
                        if df is None or dt not in df.index:
                            continue
                        row = df.loc[dt]
                        px = float(row["Close"])
                        pos["last_px"] = px

                        weak_rank = (meta is None) or (meta["rank_pct"] < 0.65)
                        lost_100dma = pd.notna(row["dma_100"]) and (px < float(row["dma_100"]))

                        if weak_rank and lost_100dma:
                            if bool(row["circuit_lock"]):
                                circuit_holds += 1
                                continue

                            inst_key = token_map.get(sym, pos.get("instrument_key", ""))
                            res = {"mode": "NO_TOKEN", "accepted": True}
                            if inst_key:
                                res = send_upstox_order_v3(
                                    UPSTOX_ACCESS_TOKEN, inst_key, "SELL", pos["shares"], px, dry_run=dry_run
                                )
                                order_audit.append({"Date": dt_str, "Symbol": sym, "Side": "SELL", "Shares": pos["shares"], "Audit": res})

                            if not res.get("accepted", False):
                                continue

                            book.pop(sym)
                            gross_val = pos["shares"] * px
                            charges = calc_sell_charges(gross_val)
                            net_val = gross_val - charges
                            cash += net_val
                            turnover += gross_val
                            total_charges += charges
                            net_pnl = net_val - pos["total_cost"]
                            mult = net_val / pos["total_cost"]
                            closed.append({
                                "Ticker": sym,
                                "Sector": pos.get("sector", day_sectors.get(sym, "Diversified")),
                                "BuyDate": pos["buy_date"],
                                "SellDate": dt_str,
                                "DaysHeld": (dt - pd.to_datetime(pos["buy_date"])).days,
                                "BuyPx": round(pos["buy_px"], 2),
                                "SellPx": round(px, 2),
                                "NetPnL": round(net_pnl, 2),
                                "Charges": charges,
                                "ReturnPct": round((mult - 1.0) * 100, 2),
                                "Multiple": round(mult, 2),
                                "Reason": "Rank <65% + <100DMA",
                            })
                            rebalance_sells.append(sym)
                            alerts_to_send.append(
                                f"🟠 <b>REBALANCE SELL {sym}</b> ({dt_str}) @ ₹{px:,.2f} | Net P&L: ₹{net_pnl:,.0f} ({(mult-1)*100:+.1f}%)"
                            )

                if breadth < BREADTH_FLOOR_LOW:
                    exposure_scale = 0.0
                elif breadth < BREADTH_FLOOR_HIGH:
                    exposure_scale = 0.50
                else:
                    exposure_scale = 1.0

                if is_midmonth_day and exposure_scale < 1.0:
                    exposure_scale = 0.0

                slots_free = MAX_HOLDINGS - len(book)
                if slots_free > 0 and exposure_scale > 0.0:
                    sector_counts: dict[str, int] = {}
                    for s_held, p_held in book.items():
                        sec = p_held.get("sector", day_sectors.get(s_held, "Diversified"))
                        sector_counts[sec] = sector_counts.get(sec, 0) + 1

                    eligible_entries = sdf[
                        (~sdf["sym"].isin(book.keys()))
                        & (sdf["rank_pct"] >= 0.85)
                        & (sdf["px"] > sdf["dma_200"])
                    ].sort_values("alpha_score", ascending=False)

                    selected_rows = []
                    for _, cand in eligible_entries.iterrows():
                        if len(selected_rows) >= slots_free:
                            break
                        c_sym = cand["sym"]
                        cd_exp = cooldown_until.get(c_sym)
                        if cd_exp and dt_str < cd_exp:
                            continue
                        c_sec = cand["sector"]
                        if c_sec != "Diversified" and sector_counts.get(c_sec, 0) >= MAX_SECTOR_POSITIONS:
                            continue
                        selected_rows.append(cand)
                        sector_counts[c_sec] = sector_counts.get(c_sec, 0) + 1

                    if selected_rows:
                        held_val = sum(
                            pos["shares"] * float(enriched[s].loc[dt, "Close"])
                            if (s in enriched and dt in enriched[s].index)
                            else pos["shares"] * float(pos.get("last_px", pos["buy_px"]))
                            for s, pos in book.items()
                        )
                        total_nav = cash + held_val
                        deployable_cash = cash * exposure_scale

                        inv_vols = [1.0 / max(0.15, float(r["vol_20d"])) for r in selected_rows]
                        rem_inv_vol = sum(inv_vols)

                        for row_pick, iv in zip(selected_rows, inv_vols):
                            sym = row_pick["sym"]
                            px = float(row_pick["px"])
                            weight = (iv / rem_inv_vol) if rem_inv_vol > 0 else 0.0
                            rem_inv_vol -= iv

                            alloc = min(
                                total_nav * SINGLE_STOCK_CAP * exposure_scale,
                                deployable_cash * weight,
                                float(row_pick["adtv_20d"]) * 0.03,
                            )
                            if alloc < 50_000 or cash < alloc:
                                continue

                            qty = int((alloc * 0.996) // px)
                            if qty <= 0:
                                continue

                            gross_cost = qty * px
                            charges = calc_buy_charges(gross_cost)
                            full_cost = round(gross_cost + charges, 2)
                            if full_cost > cash:
                                qty = max(0, qty - 1)
                                if qty <= 0:
                                    continue
                                gross_cost = qty * px
                                charges = calc_buy_charges(gross_cost)
                                full_cost = round(gross_cost + charges, 2)
                                if full_cost > cash:
                                    continue

                            inst_key = token_map.get(sym, "")
                            res = {"mode": "NO_TOKEN", "accepted": True}
                            if inst_key:
                                res = send_upstox_order_v3(
                                    UPSTOX_ACCESS_TOKEN, inst_key, "BUY", qty, px, dry_run=dry_run
                                )
                                order_audit.append({"Date": dt_str, "Symbol": sym, "Side": "BUY", "Shares": qty, "Audit": res})

                            if not res.get("accepted", False):
                                print(f"[Order Rejected] BUY {sym} on {dt_str}: {res}")
                                continue

                            cash -= full_cost
                            deployable_cash = max(0.0, deployable_cash - full_cost)
                            turnover += gross_cost
                            total_charges += charges
                            book[sym] = {
                                "instrument_key": inst_key,
                                "sector": row_pick["sector"],
                                "shares": qty,
                                "buy_date": dt_str,
                                "buy_px": px,
                                "high_watermark": px,
                                "last_px": px,
                                "trail_stop_pct": round(float(row_pick["trail_stop_pct"]), 4),
                                "total_cost": full_cost,
                            }
                            rebalance_buys.append(sym)
                            alerts_to_send.append(
                                f"🟢 <b>BUY {sym}</b> ({dt_str}) | {qty} sh @ ₹{px:,.2f} (₹{full_cost:,.0f})"
                            )

            rebalance_log.append({
                "Date": dt_str,
                "Type": "MONTH_END" if is_rebalance_day else "MID_MONTH",
                "BreadthPct": round(breadth * 100, 2),
                "ExposureScale": exposure_scale,
                "EligibleCount": len(scored),
                "Sells": rebalance_sells,
                "Buys": rebalance_buys,
            })

        held_val = 0.0
        for sym, pos in book.items():
            df = enriched.get(sym)
            if df is not None and dt in df.index:
                pos["last_px"] = float(df.loc[dt, "Close"])
            held_val += pos["shares"] * float(pos.get("last_px", pos["buy_px"]))

        nav_hist.append({
            "Date": dt_str,
            "NAV": round(cash + held_val, 2),
            "Cash": round(cash, 2),
            "Invested": round(held_val, 2),
            "Positions": len(book),
            "BreadthPct": round(breadth * 100, 2),
        })
        ledger["last_run_date"] = dt_str

    ledger["cash_balance"] = round(cash, 2)
    ledger["open_book"] = book
    ledger["closed_trades"] = closed
    ledger["nav_history"] = nav_hist
    ledger["order_audit"] = order_audit[-500:]
    ledger["rebalance_log"] = rebalance_log[-250:]
    ledger["cooldown_until"] = cooldown_until
    ledger["cumulative_turnover"] = round(turnover, 2)
    ledger["cumulative_charges"] = round(total_charges, 2)
    ledger["cumulative_liquid_yield"] = round(total_liquid_yield, 2)
    ledger["circuit_holds"] = circuit_holds

    if alerts_to_send and len(pending_days) <= 5:
        summary = f"📊 <b>Smallcap Engine ({ledger['last_run_date']})</b>\n" + "\n".join(alerts_to_send[:15])
        send_telegram_alert(summary)

    return ledger


def export_reports(ledger: dict) -> None:
    nav_df = pd.DataFrame(ledger["nav_history"])
    trades_df = pd.DataFrame(ledger["closed_trades"])
    if nav_df.empty:
        print("[Report] No NAV rows yet.")
        return

    nav_csv = nav_df.to_csv(index=False)
    atomic_write_text(os.path.join(REPORT_DIR, "upstox_nav_history.csv"), nav_csv)
    atomic_write_text("upstox_nav_history.csv", nav_csv)

    if not trades_df.empty:
        atomic_write_text(os.path.join(REPORT_DIR, "upstox_closed_trades.csv"), trades_df.to_csv(index=False))

    # Build Stock & Sector P&L Attribution
    attr_rows = []
    realized_by_sym: dict[str, float] = {}
    sector_realized: dict[str, float] = {}
    sector_unrealized: dict[str, float] = {}
    sector_mkt_val: dict[str, float] = {}

    for t in ledger.get("closed_trades", []):
        sym = t.get("Ticker", "")
        sec = t.get("Sector", "Diversified")
        pnl = float(t.get("NetPnL", 0.0))
        realized_by_sym[sym] = realized_by_sym.get(sym, 0.0) + pnl
        sector_realized[sec] = sector_realized.get(sec, 0.0) + pnl

    open_syms = set()
    for sym, pos in (ledger.get("open_book") or {}).items():
        open_syms.add(sym)
        sec = pos.get("sector", "Diversified")
        shares = float(pos.get("shares", 0))
        px = float(pos.get("last_px", pos.get("buy_px", 0)))
        cost = float(pos.get("total_cost", shares * float(pos.get("buy_px", 0))))
        mkt = shares * px
        unr = mkt - cost
        real_pnl = realized_by_sym.get(sym, 0.0)

        sector_unrealized[sec] = sector_unrealized.get(sec, 0.0) + unr
        sector_mkt_val[sec] = sector_mkt_val.get(sec, 0.0) + mkt

        attr_rows.append({
            "Symbol": sym,
            "Sector": sec,
            "Status": "OPEN",
            "RealizedPnL": round(real_pnl, 2),
            "UnrealizedPnL": round(unr, 2),
            "TotalPnL": round(real_pnl + unr, 2),
            "MarketValue": round(mkt, 2),
        })

    for sym, real_pnl in realized_by_sym.items():
        if sym not in open_syms:
            attr_rows.append({
                "Symbol": sym,
                "Sector": "Closed",
                "Status": "CLOSED",
                "RealizedPnL": round(real_pnl, 2),
                "UnrealizedPnL": 0.0,
                "TotalPnL": round(real_pnl, 2),
                "MarketValue": 0.0,
            })

    if attr_rows:
        attr_df = pd.DataFrame(attr_rows).sort_values("TotalPnL", ascending=False)
        atomic_write_text(os.path.join(REPORT_DIR, "attribution_by_stock.csv"), attr_df.to_csv(index=False))

    all_sectors = sorted(set(sector_realized.keys()) | set(sector_unrealized.keys()) | set(sector_mkt_val.keys()))
    if all_sectors:
        sec_rows = []
        for sec in all_sectors:
            sr = sector_realized.get(sec, 0.0)
            su = sector_unrealized.get(sec, 0.0)
            sec_rows.append({
                "Sector": sec,
                "RealizedPnL": round(sr, 2),
                "UnrealizedPnL": round(su, 2),
                "TotalPnL": round(sr + su, 2),
                "OpenMarketValue": round(sector_mkt_val.get(sec, 0.0), 2),
            })
        sec_df = pd.DataFrame(sec_rows).sort_values("TotalPnL", ascending=False)
        atomic_write_text(os.path.join(REPORT_DIR, "attribution_by_sector.csv"), sec_df.to_csv(index=False))

    print(
        f"[Report] NAV through {nav_df['Date'].iloc[-1]}: ₹{float(nav_df['NAV'].iloc[-1]):,.2f} | "
        f"Open: {len(ledger['open_book'])} | Closed: {len(ledger['closed_trades'])} | "
        f"Charges: ₹{ledger.get('cumulative_charges', 0):,.2f} | Liquid Yield: ₹{ledger.get('cumulative_liquid_yield', 0):,.2f}"
    )


if __name__ == "__main__":
    t0 = time.time()
    ledger = load_ledger()
    snapshots, symbols, sector_map = load_dated_universes()
    token_map = map_upstox_equity_tokens(symbols)
    bars = fetch_upstox_daily_candles(token_map, UPSTOX_ACCESS_TOKEN, ledger.get("backtest_start_date", BACKTEST_START_DATE))
    enriched = build_features(bars)
    updated = run_upstox_paper_step(ledger, enriched, token_map, sector_map, snapshots=snapshots)
    save_ledger(updated)
    export_reports(updated)
    print(f"[Done] Completed in {time.time() - t0:.1f}s.")
