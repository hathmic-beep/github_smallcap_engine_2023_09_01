import json
import os
from datetime import datetime, time as dtime, timedelta, timezone
import requests

LEDGER_FILE = "upstox_paper_ledger.json"
INTRADAY_FILE = "upstox_intraday_live.json"
DEFAULT_TRAIL_STOP = 0.25
NEAR_STOP_BUFFER = 0.05  # Alert when within 5% of trailing stop

UPSTOX_ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
FORCE_INTRADAY_RUN = os.getenv("FORCE_INTRADAY_RUN", "false").lower() == "true"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

IST = timezone(timedelta(hours=5, minutes=30))

import tempfile

def _atomic_write_json(filepath: str, payload: dict) -> None:
    parent = os.path.dirname(os.path.abspath(filepath)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise

MARKET_OPEN_IST = dtime(9, 15)
MARKET_CLOSE_IST = dtime(15, 35)


def is_nse_market_open(now_ist: datetime) -> bool:
    if now_ist.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    t = now_ist.time()
    return MARKET_OPEN_IST <= t <= MARKET_CLOSE_IST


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
        print(f"[Telegram] Warning: {exc}")


def fetch_ltp_quotes(instrument_keys: list[str], access_token: str) -> dict[str, dict]:
    if not instrument_keys:
        return {}

    url = "https://api.upstox.com/v3/market-quote/ltp"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    quotes_map = {}

    chunk_size = 50
    for i in range(0, len(instrument_keys), chunk_size):
        batch = instrument_keys[i : i + chunk_size]
        resp = requests.get(
            url,
            params={"instrument_key": ",".join(batch)},
            headers=headers,
            timeout=15,
        )
        resp.raise_for_status()
        raw_data = resp.json().get("data", {})

        for resp_key, q in raw_data.items():
            inst = q.get("instrument_token") or resp_key
            ltp = float(q.get("last_price") or q.get("ltp") or 0.0)
            cp = float(q.get("cp") or q.get("close_price") or 0.0)
            if ltp > 0:
                quotes_map[inst] = {"ltp": ltp, "cp": cp}

    return quotes_map


def main() -> None:
    now_ist = datetime.now(IST)
    if not FORCE_INTRADAY_RUN and not is_nse_market_open(now_ist):
        print(f"[Intraday] Skipping outside NSE market hours ({now_ist.strftime('%Y-%m-%d %H:%M:%S')} IST).")
        return

    if not UPSTOX_ACCESS_TOKEN:
        send_telegram_alert("⚠️ <b>Upstox Intraday Feed:</b> UPSTOX_ACCESS_TOKEN is missing or expired.")
        raise RuntimeError("UPSTOX_ACCESS_TOKEN environment variable is missing.")

    if not os.path.exists(LEDGER_FILE):
        raise FileNotFoundError(f"{LEDGER_FILE} not found in working directory.")

    with open(LEDGER_FILE, "r", encoding="utf-8") as f:
        ledger = json.load(f)

    open_book = ledger.get("open_book") or {}
    cash = float(ledger.get("cash_balance", 0.0))

    instrument_keys = [
        pos["instrument_key"]
        for pos in open_book.values()
        if isinstance(pos, dict) and pos.get("instrument_key")
    ]

    today_str = now_ist.strftime("%Y-%m-%d")
    time_str = now_ist.strftime("%H:%M:%S")

    quotes_map = fetch_ltp_quotes(instrument_keys, UPSTOX_ACCESS_TOKEN)

    invested = 0.0
    stop_alerts = []
    near_stop_alerts = []
    ledger_modified = False

    for sym, pos in open_book.items():
        shares = int(pos.get("shares", 0))
        inst = pos.get("instrument_key")
        fallback_px = float(pos.get("last_px") or pos.get("buy_px") or 0.0)
        ltp = quotes_map.get(inst, {}).get("ltp", fallback_px)

        invested += shares * ltp

        stored_hwm = float(pos.get("high_watermark") or ltp)
        if ltp > stored_hwm:
            pos["high_watermark"] = round(ltp, 2)
            ledger_modified = True
            hwm = ltp
        else:
            hwm = stored_hwm

        stop_pct = float(pos.get("trail_stop_pct") or DEFAULT_TRAIL_STOP)
        trail_stop = round(hwm * (1.0 - stop_pct), 2)
        dist_to_stop_pct = ((ltp - trail_stop) / ltp * 100.0) if ltp > 0 else 0.0

        if ltp <= trail_stop:
            stop_alerts.append({
                "symbol": sym,
                "ltp": round(ltp, 2),
                "high_watermark": round(hwm, 2),
                "trail_stop": trail_stop,
                "stop_pct": round(stop_pct * 100, 1),
            })
        elif dist_to_stop_pct <= (NEAR_STOP_BUFFER * 100.0):
            near_stop_alerts.append({
                "symbol": sym,
                "ltp": round(ltp, 2),
                "trail_stop": trail_stop,
                "buffer_pct": round(dist_to_stop_pct, 2),
            })

    if ledger_modified:
        _atomic_write_json(LEDGER_FILE, ledger)

    live_nav = round(cash + invested, 2)

    existing = {"date": today_str, "nav_points": []}
    if os.path.exists(INTRADAY_FILE):
        try:
            with open(INTRADAY_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and loaded.get("date") == today_str:
                existing = loaded
        except Exception as exc:
            print(f"[Intraday] Warning reading existing {INTRADAY_FILE}: {exc}")

    nav_points = list(existing.get("nav_points") or [])
    nav_points.append({"time": time_str, "nav": live_nav})

    payload = {
        "date": today_str,
        "updated_ist": f"{today_str} {time_str} IST",
        "live_nav": live_nav,
        "cash": round(cash, 2),
        "invested": round(invested, 2),
        "quotes": quotes_map,
        "stop_alerts": stop_alerts,
        "near_stop_alerts": near_stop_alerts,
        "nav_points": nav_points[-300:],
    }

    _atomic_write_json(INTRADAY_FILE, payload)

    if stop_alerts:
        lines = [
            f"• <b>{a['symbol']}</b>: LTP ₹{a['ltp']:,.2f} <= Stop ₹{a['trail_stop']:,.2f} ({a['stop_pct']}%)"
            for a in stop_alerts
        ]
        send_telegram_alert(f"🚨 <b>Intraday Trailing Stop Breach ({time_str} IST)</b>\n" + "\n".join(lines))

    print(
        f"[Intraday] {today_str} {time_str} IST | "
        f"Live NAV: ₹{live_nav:,.2f} | Stop Alerts: {len(stop_alerts)} | Near Stops: {len(near_stop_alerts)}"
    )


if __name__ == "__main__":
    main()
