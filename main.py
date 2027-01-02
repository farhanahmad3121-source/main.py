import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

import numpy as np
import pandas as pd
import requests
from flask import Flask

IST = timezone(timedelta(hours=5, minutes=30))
BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

SYMBOL = os.getenv("SYMBOL", "BTCUSDT").upper()
TF_INTERVAL = os.getenv("TF_INTERVAL", "15m")  # "1m" या "15m"
SL_PTS = float(os.getenv("SL_PTS", "400"))
TP_PTS = float(os.getenv("TP_PTS", "800"))
SEEN_FILE = Path(os.getenv("SEEN_FILE", "/tmp/slot_6_9_seen.json"))

app = Flask(__name__)
STATUS: Dict = {"mode": "IDLE", "last_check_ist": None, "last_source": "NONE", "last_error": None}


def send_telegram(text: str) -> None:
    if not BOT_TOKEN or not CHAT_ID:
        print(text, flush=True)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )
    except Exception as e:
        print(f"[TG_ERR] {e}", flush=True)


def in_6_to_9_ist(now_ist: datetime) -> bool:
    mins = now_ist.hour * 60 + now_ist.minute
    return (18 * 60) <= mins < (21 * 60)


def seconds_until_6pm_ist(now_ist: datetime) -> int:
    target = now_ist.replace(hour=18, minute=0, second=0, microsecond=0)
    if now_ist >= target:
        target += timedelta(days=1)
    return max(1, int((target - now_ist).total_seconds()))


def fetch_klines(interval: str, limit: int = 80) -> Tuple[pd.DataFrame, str]:
    for base in [
        "https://data-api.binance.vision/api/v3/klines",
        "https://api.binance.com/api/v3/klines",
        "https://api.binance.us/api/v3/klines",
    ]:
        try:
            r = requests.get(base, params={"symbol": SYMBOL, "interval": interval, "limit": limit}, timeout=12)
            if r.status_code in (451, 403, 429, 404):
                continue
            r.raise_for_status()
            rows = r.json()
            if rows:
                df = pd.DataFrame(
                    rows,
                    columns=[
                        "open_time", "open", "high", "low", "close", "volume",
                        "close_time", "qav", "trades", "tbbav", "tbqav", "ignore",
                    ],
                )
                df["time_ist"] = pd.to_datetime(df["open_time"].astype("int64"), unit="ms", utc=True).dt.tz_convert("Asia/Kolkata")
                for c in ("open", "high", "low", "close"):
                    df[c] = df[c].astype(float)
                return df[["time_ist", "open", "high", "low", "close"]].sort_values("time_ist").reset_index(drop=True), base.split("/")[2]
        except Exception:
            continue

    bybit_iv = {"1m": "1", "5m": "5", "15m": "15", "1h": "60"}.get(interval, "15")
    try:
        r = requests.get(
            "https://api.bybit.com/v5/market/kline",
            params={"category": "spot", "symbol": SYMBOL, "interval": bybit_iv, "limit": limit},
            timeout=12,
        )
        if r.ok:
            rows = list(reversed((r.json().get("result") or {}).get("list") or []))
            if rows:
                df = pd.DataFrame(rows, columns=["open_time", "open", "high", "low", "close", "volume", "turnover"])
                df["time_ist"] = pd.to_datetime(df["open_time"].astype("int64"), unit="ms", utc=True).dt.tz_convert("Asia/Kolkata")
                for c in ("open", "high", "low", "close"):
                    df[c] = df[c].astype(float)
                return df[["time_ist", "open", "high", "low", "close"]].sort_values("time_ist").reset_index(drop=True), "api.bybit.com"
    except Exception:
        pass

    return pd.DataFrame(), "NONE"


def add_ha(df: pd.DataFrame) -> pd.DataFrame:
    o, h, l, c = df["open"].to_numpy(float), df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float)
    ha_c = (o + h + l + c) / 4.0
    ha_o = np.empty(len(df), float)
    ha_o[0] = (o[0] + c[0]) / 2.0
    for i in range(1, len(df)):
        ha_o[i] = (ha_o[i - 1] + ha_c[i - 1]) / 2.0
    out = df.copy()
    out["ha_o"], out["ha_c"] = ha_o, ha_c
    out["ha_h"] = np.maximum.reduce([h, ha_o, ha_c])
    out["ha_l"] = np.minimum.reduce([l, ha_o, ha_c])
    return out


def detect_confirmed_star(ho, hh, hl, hc, i: int) -> Tuple[Optional[str], Optional[str]]:
    if i < 2:
        return None, None
    b1, b2, b3 = abs(hc[i - 2] - ho[i - 2]), abs(hc[i - 1] - ho[i - 1]), abs(hc[i] - ho[i])
    r1, r3 = max(hh[i - 2] - hl[i - 2], 1e-9), max(hh[i] - hl[i], 1e-9)
    mid1 = (ho[i - 2] + hc[i - 2]) / 2.0

    # Morning Star (BUY)
    if (hc[i - 2] < ho[i - 2]) and (b1 / r1 >= 0.40) and (b2 <= min(b1, b3) * 0.35) and (hc[i] > ho[i]) and (b3 / r3 >= 0.40) and (hc[i] >= mid1):
        return "BUY", "Heikin Ashi Morning Star"
    # Evening Star (SELL)
    if (hc[i - 2] > ho[i - 2]) and (b1 / r1 >= 0.40) and (b2 <= min(b1, b3) * 0.35) and (hc[i] < ho[i]) and (b3 / r3 >= 0.40) and (hc[i] <= mid1):
        return "SELL", "Heikin Ashi Evening Star"
    return None, None


def load_seen() -> Set[str]:
    if SEEN_FILE.exists():
        try:
            return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()


def save_seen(seen: Set[str]) -> None:
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(sorted(list(seen))[-500:]), encoding="utf-8")


def loop_6_to_9() -> None:
    seen = load_seen()
    announced_day: Optional[str] = None
    poll_sec = 30 if TF_INTERVAL == "1m" else 60

    while True:
        now = datetime.now(IST)
        today = now.strftime("%Y-%m-%d")

        if not in_6_to_9(now):
            STATUS["mode"] = "SLEEPING_OUTSIDE_6_9_PM"
            time.sleep(min(seconds_until_6pm_ist(now), 900))
            continue

        STATUS["mode"] = "ACTIVE_6_9_PM"
        if announced_day != today:
            announced_day = today
            send_telegram(f"<b>6–9 PM Slot ON</b> — {SYMBOL} ({TF_INTERVAL}) का सेटअप चेक हो रहा है।")

        try:
            df, src = fetch_klines(TF_INTERVAL, limit=80)
            STATUS["last_check_ist"] = datetime.now(IST).strftime("%H:%M:%S IST")
            STATUS["last_source"] = src
            STATUS["last_error"] = None

            if not df.empty and len(df) >= 4:
                df = add_ha(df)
                ho, hh, hl, hc = df["ha_o"].to_numpy(), df["ha_h"].to_numpy(), df["ha_l"].to_numpy(), df["ha_c"].to_numpy()

                # आखिरी बंद हुई कैंडल पर चेक
                i = len(df) - 2
                t = df["time_ist"].iloc[i]
                if 18 <= t.hour < 21:
                    side, pattern = detect_confirmed_star(ho, hh, hl, hc, i)
                    if side:
                        key = f"{t.strftime('%Y-%m-%d %H:%M')}|{TF_INTERVAL}|{side}"
                        if key not in seen:
                            price = float(df["close"].iloc[i])
                            sl = price - SL_PTS if side == "BUY" else price + SL_PTS
                            tp = price + TP_PTS if side == "BUY" else price - TP_PTS
                            send_telegram(
                                f"✅ <b>अब बन गया है! ({pattern})</b>\n"
                                f"• Pair: <b>{SYMBOL}</b> ({TF_INTERVAL}) | Source: <code>{src}</code>\n"
                                f"• समय: <b>{t.strftime('%H:%M IST')}</b> | Side: <b>{side}</b>\n"
                                f"• Entry: <code>{price:.2f}</code> | SL: <code>{sl:.2f}</code> | TP: <code>{tp:.2f}</code>"
                            )
                            seen.add(key)
                            save_seen(seen)
        except Exception as e:
            STATUS["last_error"] = str(e)
            print(f"[ERR] {e}", flush=True)

        time.sleep(poll_sec)


@app.get("/")
def health():
    return {"ok": True, "slot": "18:00-21:00 IST", "tf": TF_INTERVAL, "status": STATUS}, 200


if not getattr(app, "_slot_started", False):
    app._slot_started = True
    threading.Thread(target=loop_6_to_9, daemon=True).start()


if __name__ == "__main__":
    loop_6_to_9()
