import os
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import requests

IST = timezone(timedelta(hours=5, minutes=30))
BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
CHAT_ID = os.getenv("TG_CHAT_ID", "")


def send_telegram(text: str):
    if not BOT_TOKEN or not CHAT_ID:
        print(text)
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for i in range(0, len(text), 3800):
        requests.post(url, json={"chat_id": CHAT_ID, "text": text[i:i + 3800], "parse_mode": "HTML"}, timeout=20)


def fetch_btc_day(day_ist: datetime, interval: str = "1h") -> pd.DataFrame:
    start_ist = day_ist.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=6)
    end_ist = day_ist.replace(hour=23, minute=59, second=59, microsecond=0) + timedelta(hours=6)
    r = requests.get(
        "https://api.binance.com/api/v3/klines",
        params={
            "symbol": "BTCUSDT",
            "interval": interval,
            "startTime": int(start_ist.astimezone(timezone.utc).timestamp() * 1000),
            "endTime": int(end_ist.astimezone(timezone.utc).timestamp() * 1000),
            "limit": 1000,
        },
        timeout=20,
    )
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


def report_day_to_bot(date_str: str, interval: str = "1h", sl_pts: float = 400.0, tp_pts: float = 800.0):
    day_ist = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=IST)
    df = fetch_btc_day(day_ist, interval=interval)
    if df.empty:
        send_telegram(f"<b>{date_str}</b> | डेटा नहीं मिला")
        return

    df = add_ha(df)
    ho, hh, hl, hc = df["ha_o"].to_numpy(), df["ha_h"].to_numpy(), df["ha_l"].to_numpy(), df["ha_c"].to_numpy()
    lines = [f"<b>BTCUSDT रिपोर्ट — {date_str} ({interval})</b>"]
    found = 0

    for i in range(2, len(df) - 1):
        t = df["time_ist"].iloc[i]
        if t.strftime("%Y-%m-%d") != date_str or not (18 <= t.hour < 24):
            continue

        b1, b2, b3 = abs(hc[i - 2] - ho[i - 2]), abs(hc[i - 1] - ho[i - 1]), abs(hc[i] - ho[i])
        r1, r3 = max(hh[i - 2] - hl[i - 2], 1e-9), max(hh[i] - hl[i], 1e-9)
        mid1 = (ho[i - 2] + hc[i - 2]) / 2.0

        side = name = None
        if (hc[i - 2] < ho[i - 2]) and (b1 / r1 >= 0.4) and (b2 <= min(b1, b3) * 0.35) and (hc[i] > ho[i]) and (b3 / r3 >= 0.4) and (hc[i] >= mid1):
            side, name = "BUY", "Heikin Ashi Morning Star"
        elif (hc[i - 2] > ho[i - 2]) and (b1 / r1 >= 0.4) and (b2 <= min(b1, b3) * 0.35) and (hc[i] < ho[i]) and (b3 / r3 >= 0.4) and (hc[i] <= mid1):
            side, name = "SELL", "Heikin Ashi Evening Star"
        if not side:
            continue

        found += 1
        entry = float(df["open"].iloc[i + 1])
        sl = entry - sl_pts if side == "BUY" else entry + sl_pts
        tp = entry + tp_pts if side == "BUY" else entry - tp_pts

        max_up = entry
        max_dn = entry
        status = "OPEN"
        hit_time = t.strftime("%H:%M")
        pts_move = 0.0

        for j in range(i + 1, min(i + 25, len(df))):
            hi, lo = float(df["high"].iloc[j]), float(df["low"].iloc[j])
            max_up = max(max_up, hi)
            max_dn = min(max_dn, lo)
            hit_time = df["time_ist"].iloc[j].strftime("%H:%M")

            if side == "BUY":
                if lo <= sl:
                    status, pts_move = "LOSS", -sl_pts
                    break
                if hi >= tp:
                    status, pts_move = "PROFIT (WIN)", tp_pts
                    break
            else:
                if hi >= sl:
                    status, pts_move = "LOSS", -sl_pts
                    break
                if lo <= tp:
                    status, pts_move = "PROFIT (WIN)", tp_pts
                    break

        peak_pts = (max_up - entry) if side == "BUY" else (entry - max_dn)
        lines.append(
            f"\n• <b>{t.strftime('%H:%M')} IST</b> | {name} ({side})"
            f"\n  Entry: <code>{entry:.2f}</code> | ऊपर गई: <code>{max_up:.2f}</code> | नीचे गई: <code>{max_dn:.2f}</code>"
            f"\n  Peak: <b>{peak_pts:+.2f} pts</b> | SL: <code>{sl:.2f}</code> | TP: <code>{tp:.2f}</code>"
            f"\n  नतीजा: <b>{status}</b> ({pts_move:+.2f} pts) @ <b>{hit_time} IST</b>"
        )

    if found == 0:
        lines.append("6 PM–12 AM IST में कोई Morning/Evening Star नहीं बना।")
    send_telegram("\n".join(lines))


if __name__ == "__main__":
    for d in ["2026-12-31", "2026-12-30", "2026-12-29"]:
        report_day_to_bot(d, interval="1h", sl_pts=400.0, tp_pts=800.0)
