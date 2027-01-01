import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import numpy as np
import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = Path("btc_rotate_state.json")
CANDLES_LOG = Path("btc_candles_log.jsonl")


def fetch_btc_range(start_ist: datetime, end_ist: datetime, interval: str = "1h") -> pd.DataFrame:
    url = "https://api.binance.com/api/v3/klines"
    params = {
        "symbol": "BTCUSDT",
        "interval": interval,
        "startTime": int(start_ist.astimezone(timezone.utc).timestamp() * 1000),
        "endTime": int(end_ist.astimezone(timezone.utc).timestamp() * 1000),
        "limit": 1000,
    }
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    rows = r.json()
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "qav", "trades", "tbbav", "tbqav", "ignore"
    ])
    df["time_ist"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.tz_convert("Asia/Kolkata")
    for k in ("open", "high", "low", "close"):
        df[k] = df[k].astype(float)
    return df[["time_ist", "open", "high", "low", "close"]].sort_values("time_ist").reset_index(drop=True)


def add_ha_and_names(df: pd.DataFrame) -> pd.DataFrame:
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

    names = []
    for i in range(len(out)):
        body = abs(ha_c[i] - ha_o[i])
        rng = max(out["ha_h"].iloc[i] - out["ha_l"].iloc[i], 1e-9)
        base = "Heikin Ashi Green" if ha_c[i] >= ha_o[i] else "Heikin Ashi Red"
        names.append(f"{base} Doji" if body / rng <= 0.12 else base)
    out["candle_name"] = names
    return out


def run_candle_walk(step_days: int = 2, interval: str = "1h", sl_pct: float = 0.006, tp_pct: float = 0.012):
    cursor = (
        datetime.fromisoformat(json.loads(STATE_FILE.read_text(encoding="utf-8"))["cursor_ist"])
        if STATE_FILE.exists()
        else datetime(2026, 1, 1, 0, 0, tzinfo=IST)
    )
    win_start = cursor - timedelta(hours=6)
    win_end = cursor + timedelta(days=step_days)

    df = fetch_btc_range(win_start, win_end, interval=interval)
    if df.empty:
        print(f"[NO_DATA] {cursor.strftime('%Y-%m-%d')} -> {win_end.strftime('%Y-%m-%d')}")
        return

    df = add_ha_and_names(df)
    ho, hh, hl, hc = df["ha_o"].to_numpy(), df["ha_h"].to_numpy(), df["ha_l"].to_numpy(), df["ha_c"].to_numpy()
    names = df["candle_name"].tolist()

    with CANDLES_LOG.open("a", encoding="utf-8") as f:
        for i in range(2, len(df) - 1):
            t = df["time_ist"].iloc[i]
            if t < cursor or t >= win_end or not (18 <= t.hour < 24):
                continue

            b1, b2, b3 = abs(hc[i - 2] - ho[i - 2]), abs(hc[i - 1] - ho[i - 1]), abs(hc[i] - ho[i])
            r1, r3 = max(hh[i - 2] - hl[i - 2], 1e-9), max(hh[i] - hl[i], 1e-9)
            mid1 = (ho[i - 2] + hc[i - 2]) / 2.0

            pattern = side = None
            if (hc[i - 2] < ho[i - 2]) and (b1 / r1 >= 0.4) and (b2 <= min(b1, b3) * 0.35) and (hc[i] > ho[i]) and (b3 / r3 >= 0.4) and (hc[i] >= mid1):
                side, pattern = "BUY", "Heikin Ashi Morning Star"
            elif (hc[i - 2] > ho[i - 2]) and (b1 / r1 >= 0.4) and (b2 <= min(b1, b3) * 0.35) and (hc[i] < ho[i]) and (b3 / r3 >= 0.4) and (hc[i] <= mid1):
                side, pattern = "SELL", "Heikin Ashi Evening Star"

            row = {
                "time_ist": t.strftime("%Y-%m-%d %H:%M"),
                "slot": "6-9 PM" if t.hour < 21 else "After 9 PM",
                "candle": names[i],
                "ha_o": round(float(ho[i]), 2),
                "ha_c": round(float(hc[i]), 2),
                "pattern": pattern or "NONE",
                "side": side or "-",
            }

            if side:
                entry = float(df["open"].iloc[i + 1])
                sl = entry * (1 - sl_pct) if side == "BUY" else entry * (1 + sl_pct)
                tp = entry * (1 + tp_pct) if side == "BUY" else entry * (1 - tp_pct)
                outcome = "OPEN"
                for j in range(i + 1, min(i + 25, len(df))):
                    hi, lo = float(df["high"].iloc[j]), float(df["low"].iloc[j])
                    if (side == "BUY" and lo <= sl) or (side == "SELL" and hi >= sl):
                        outcome = "LOSS"
                        break
                    if (side == "BUY" and hi >= tp) or (side == "SELL" and lo <= tp):
                        outcome = "WIN"
                        break
                row.update({"entry": round(entry, 2), "sl": round(sl, 2), "tp": round(tp, 2), "result": outcome})
                print(f"{row['time_ist']} | {row['candle']} | {pattern} ({side}) | E:{row['entry']} SL:{row['sl']} TP:{row['tp']} -> {outcome}")
            else:
                print(f"{row['time_ist']} | {row['candle']} | HA_O:{row['ha_o']} HA_C:{row['ha_c']}")

            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    STATE_FILE.write_text(json.dumps({"cursor_ist": win_end.isoformat()}), encoding="utf-8")


if __name__ == "__main__":
    run_candle_walk(step_days=2, interval="1h")
    time.sleep(1)
