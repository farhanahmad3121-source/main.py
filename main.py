import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

STATE_FILE = Path(os.getenv("STATE_FILE", "btc_reverse_state.json"))
LOG_FILE = Path(os.getenv("LOG_FILE", "btc_reverse_candles.jsonl"))

BINANCE_URLS = [
    "https://data-api.binance.vision/api/v3/klines",
    "https://api.binance.com/api/v3/klines",
    "https://api.binance.us/api/v3/klines",
]


def send_telegram(text: str) -> None:
    if not BOT_TOKEN or not CHAT_ID:
        print(text)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for i in range(0, len(text), 3800):
        chunk = text[i : i + 3800]
        try:
            requests.post(
                url,
                json={"chat_id": CHAT_ID, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=20,
            )
        except Exception as e:
            print(f"[TG_ERR] {e}")


def _klines_to_df(rows: List[list], from_bybit: bool = False) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    if from_bybit:
        # Bybit returns newest first: [startTime, open, high, low, close, volume, turnover]
        rows = list(reversed(rows))
        df = pd.DataFrame(rows, columns=["open_time", "open", "high", "low", "close", "volume", "turnover"])
    else:
        df = pd.DataFrame(
            rows,
            columns=[
                "open_time", "open", "high", "low", "close", "volume",
                "close_time", "qav", "trades", "tbbav", "tbqav", "ignore",
            ],
        )
    df["time_ist"] = pd.to_datetime(df["open_time"].astype("int64"), unit="ms", utc=True).dt.tz_convert("Asia/Kolkata")
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    return df[["time_ist", "open", "high", "low", "close"]].sort_values("time_ist").drop_duplicates("time_ist").reset_index(drop=True)


def fetch_btc_range(start_ist: datetime, end_ist: datetime, interval: str = "1h") -> Tuple[pd.DataFrame, str]:
    start_ms = int(start_ist.astimezone(timezone.utc).timestamp() * 1000)
    end_ms = int(end_ist.astimezone(timezone.utc).timestamp() * 1000)

    for base in BINANCE_URLS:
        try:
            r = requests.get(
                base,
                params={"symbol": "BTCUSDT", "interval": interval, "startTime": start_ms, "endTime": end_ms, "limit": 1000},
                timeout=20,
            )
            if r.status_code in (451, 403, 429):
                continue
            r.raise_for_status()
            df = _klines_to_df(r.json(), from_bybit=False)
            if not df.empty:
                return df, base.split("/")[2]
        except Exception:
            continue

    # Fallback: Bybit v5 kline (interval in minutes for 1h -> "60")
    bybit_iv = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240"}.get(interval, "60")
    try:
        r = requests.get(
            "https://api.bybit.com/v5/market/kline",
            params={"category": "spot", "symbol": "BTCUSDT", "interval": bybit_iv, "start": start_ms, "end": end_ms, "limit": 1000},
            timeout=20,
        )
        r.raise_for_status()
        rows = (r.json().get("result") or {}).get("list") or []
        df = _klines_to_df(rows, from_bybit=True)
        if not df.empty:
            return df, "api.bybit.com"
    except Exception:
        pass

    return pd.DataFrame(), "NONE"


def add_ha_and_names(df: pd.DataFrame) -> pd.DataFrame:
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)

    ha_c = (o + h + l + c) / 4.0
    ha_o = np.empty(len(df), float)
    ha_o[0] = (o[0] + c[0]) / 2.0
    for i in range(1, len(df)):
        ha_o[i] = (ha_o[i - 1] + ha_c[i - 1]) / 2.0

    ha_h = np.maximum.reduce([h, ha_o, ha_c])
    ha_l = np.minimum.reduce([l, ha_o, ha_c])

    names = []
    for i in range(len(df)):
        body = abs(ha_c[i] - ha_o[i])
        rng = max(ha_h[i] - ha_l[i], 1e-9)
        base = "Heikin Ashi Green" if ha_c[i] >= ha_o[i] else "Heikin Ashi Red"
        names.append(f"{base} Doji" if body / rng <= 0.12 else base)

    out = df.copy()
    out["ha_o"], out["ha_h"], out["ha_l"], out["ha_c"] = ha_o, ha_h, ha_l, ha_c
    out["candle_name"] = names
    return out


def detect_star(ho, hh, hl, hc, i: int) -> Tuple[Optional[str], Optional[str]]:
    if i < 2:
        return None, None
    b1, b2, b3 = abs(hc[i - 2] - ho[i - 2]), abs(hc[i - 1] - ho[i - 1]), abs(hc[i] - ho[i])
    r1, r3 = max(hh[i - 2] - hl[i - 2], 1e-9), max(hh[i] - hl[i], 1e-9)
    mid1 = (ho[i - 2] + hc[i - 2]) / 2.0

    if (hc[i - 2] < ho[i - 2]) and (b1 / r1 >= 0.4) and (b2 <= min(b1, b3) * 0.35) and (hc[i] > ho[i]) and (b3 / r3 >= 0.4) and (hc[i] >= mid1):
        return "BUY", "Heikin Ashi Morning Star"
    if (hc[i - 2] > ho[i - 2]) and (b1 / r1 >= 0.4) and (b2 <= min(b1, b3) * 0.35) and (hc[i] < ho[i]) and (b3 / r3 >= 0.4) and (hc[i] <= mid1):
        return "SELL", "Heikin Ashi Evening Star"
    return None, None


def load_state() -> Dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    # उल्टा 6 महीने: 2027-01-01 से पीछे ~183 दिन (जुलाई 2026 तक)
    return {
        "cursor_date": os.getenv("START_DATE_IST", "2027-01-01"),
        "remaining_days": int(os.getenv("REVERSE_DAYS", "183")),
        "source_last": "INIT",
    }


def save_state(state: Dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def analyze_day(date_str: str, interval: str = "1h", sl_pts: float = 400.0, tp_pts: float = 800.0) -> Tuple[str, List[dict], str]:
    day_ist = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=IST)
    df, src = fetch_btc_range(day_ist - timedelta(hours=12), day_ist + timedelta(hours=36), interval=interval)
    if df.empty:
        return f"<b>{date_str}</b> | Feed blocked/empty (<code>{src}</code>)", [], src

    df = add_ha_and_names(df)
    ho, hh, hl, hc = df["ha_o"].to_numpy(), df["ha_h"].to_numpy(), df["ha_l"].to_numpy(), df["ha_c"].to_numpy()
    names = df["candle_name"].tolist()

    rows_out: List[dict] = []
    msg_lines = [f"<b>BTCUSDT | {date_str} ({interval})</b> <i>via {src}</i>"]

    for i in range(2, len(df) - 1):
        t = df["time_ist"].iloc[i]
        if t.strftime("%Y-%m-%d") != date_str or not (18 <= t.hour < 24):
            continue

        side, pattern = detect_star(ho, hh, hl, hc, i)
        slot = "6-9 PM" if t.hour < 21 else "After 9 PM"

        rec = {
            "date": date_str,
            "time_ist": t.strftime("%H:%M"),
            "slot": slot,
            "candle": names[i],
            "ha_o": round(float(ho[i]), 2),
            "ha_c": round(float(hc[i]), 2),
            "pattern": pattern or "NONE",
            "side": side or "-",
            "source": src,
        }

        if side:
            entry = float(df["open"].iloc[i + 1])
            sl = entry - sl_pts if side == "BUY" else entry + sl_pts
            tp = entry + tp_pts if side == "BUY" else entry - tp_pts

            max_up = max_dn = entry
            status = "OPEN"
            hit_time = t.strftime("%H:%M")
            pnl = 0.0

            for j in range(i + 1, min(i + 25, len(df))):
                hi, lo = float(df["high"].iloc[j]), float(df["low"].iloc[j])
                max_up = max(max_up, hi)
                max_dn = min(max_dn, lo)
                hit_time = df["time_ist"].iloc[j].strftime("%H:%M")
                if side == "BUY":
                    if lo <= sl:
                        status, pnl = "LOSS", -sl_pts
                        break
                    if hi >= tp:
                        status, pnl = "PROFIT (WIN)", tp_pts
                        break
                else:
                    if hi >= sl:
                        status, pnl = "LOSS", -sl_pts
                        break
                    if lo <= tp:
                        status, pnl = "PROFIT (WIN)", tp_pts
                        break

            peak_pts = (max_up - entry) if side == "BUY" else (entry - max_dn)
            rec.update({"entry": round(entry, 2), "max_up": round(max_up, 2), "max_dn": round(max_dn, 2), "peak_pts": round(peak_pts, 2), "sl": round(sl, 2), "tp": round(tp, 2), "status": status, "pnl": pnl, "hit_time": hit_time})
            msg_lines.append(
                f"\n• <b>{rec['time_ist']} IST</b> ({slot}) | {pattern} (<b>{side}</b>)"
                f"\n  E:<code>{entry:.2f}</code> | ↑<code>{max_up:.2f}</code> ↓<code>{max_dn:.2f}</code> | Peak:<b>{peak_pts:+.2f}</b>"
                f"\n  SL:<code>{sl:.2f}</code> TP:<code>{tp:.2f}</code> → <b>{status}</b> ({pnl:+.2f} pts @ {hit_time})"
            )
        else:
            msg_lines.append(f"• {rec['time_ist']} | {names[i]} (HA {ho[i]:.1f}→{hc[i]:.1f})")

        rows_out.append(rec)

    with LOG_FILE.open("a", encoding="utf-8") as f:
        for r in rows_out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    if not any(r["pattern"] != "NONE" for r in rows_out):
        msg_lines.append("• 6 PM–12 AM IST में कोई Morning/Evening Star नहीं बना।")

    return "\n".join(msg_lines), rows_out, src


def run_reverse_batch(batch_days: int = 2, interval: str = "1h") -> None:
    state = load_state()
    remaining = int(state.get("remaining_days", 0))
    if remaining <= 0:
        send_telegram("<b>Reverse 6M Complete</b> — सभी दिन चेक हो चुके हैं।")
        return

    cursor = datetime.strptime(state["cursor_date"], "%Y-%m-%d").replace(tzinfo=IST)
    steps = min(batch_days, remaining)

    for _ in range(steps):
        d_str = cursor.strftime("%Y-%m-%d")
        msg, _, src = analyze_day(d_str, interval=interval)
        send_telegram(msg)
        cursor = cursor - timedelta(days=1)
        remaining -= 1
        state = {"cursor_date": cursor.strftime("%Y-%m-%d"), "remaining_days": remaining, "source_last": src}
        save_state(state)
        time.sleep(1.0)


def _background_loop() -> None:
    interval_sec = int(os.getenv("STEP_INTERVAL_SEC", "300"))  # हर 5 मिनट में अगला 1–2 दिन (उल्टा)
    batch_days = int(os.getenv("BATCH_DAYS", "2"))
    tf = os.getenv("TF_INTERVAL", "1h")
    while True:
        try:
            run_reverse_batch(batch_days=batch_days, interval=tf)
        except Exception as e:
            print(f"[LOOP_ERR] {e}")
        time.sleep(interval_sec)


# Render Web Service (gunicorn main:app) के लिए तैयार WSGI app
try:
    from flask import Flask

    app = Flask(__name__)

    @app.get("/")
    def health():
        st = load_state()
        return {"status": "ok", "state": st}, 200
except Exception:
    app = None


if os.getenv("RUN_BG_THREAD", "1") == "1":
    threading.Thread(target=_background_loop, daemon=True).start()


if __name__ == "__main__":
    run_reverse_batch(batch_days=int(os.getenv("BATCH_DAYS", "2")), interval=os.getenv("TF_INTERVAL", "1h"))
