import io
import os
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

EXPORT_DIR = Path("/tmp/exports")
EXPORT_DIR.mkdir(parents=True, exist_ok=True)

BINANCE_COLS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_vol", "trades", "taker_base", "taker_quote", "ignore",
]

KLINES_ENDPOINTS = [
    "https://data-api.binance.vision/api/v3/klines",
    "https://api.binance.com/api/v3/klines",
]


def tg_api(method: str, payload: dict = None, files: dict = None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    if files:
        return requests.post(url, data=payload or {}, files=files, timeout=180)
    return requests.post(url, json=payload or {}, timeout=30)


def send_menu(chat_id: int | str, text: str = "📊 BTC Candle Exporter Menu:"):
    keyboard = {
        "inline_keyboard": [
            [{"text": "📥 1 Month / Last 30 Days ZIP (1m)", "callback_data": "export_30d"}],
            [{"text": "📅 Full 2026 ZIP (1m)", "callback_data": "export_2026"}],
        ]
    }
    tg_api("sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": keyboard})


def fetch_vision_zip_df(url: str) -> pd.DataFrame:
    resp = requests.get(url, timeout=45)
    resp.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        csv_name = zf.namelist()[0]
        with zf.open(csv_name) as f:
            df = pd.read_csv(f, header=None)
    df = df.iloc[:, :12]
    df.columns = BINANCE_COLS
    return df


def fetch_month_vision(symbol: str, interval: str, year: int, month: int) -> pd.DataFrame:
    ym = f"{year}-{month:02d}"
    url = f"https://data.binance.vision/data/spot/monthly/klines/{symbol}/{interval}/{symbol}-{interval}-{ym}.zip"
    return fetch_vision_zip_df(url)


def fetch_days_vision_fallback(symbol: str, interval: str, days: int) -> pd.DataFrame:
    now_utc = datetime.now(timezone.utc).date()
    frames = []
    for d in range(days, 0, -1):
        day_str = (now_utc - timedelta(days=d)).strftime("%Y-%m-%d")
        url = f"https://data.binance.vision/data/spot/daily/klines/{symbol}/{interval}/{symbol}-{interval}-{day_str}.zip"
        try:
            frames.append(fetch_vision_zip_df(url))
        except Exception:
            continue
    if not frames:
        return pd.DataFrame(columns=BINANCE_COLS)
    return pd.concat(frames, ignore_index=True)


def fetch_klines_batch(params: dict) -> list:
    last_err = None
    for base in KLINES_ENDPOINTS:
        try:
            r = requests.get(base, params=params, timeout=25)
            if r.status_code == 451:
                last_err = RuntimeError(f"451 from {base}")
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last_err = e
    raise last_err or RuntimeError("All klines endpoints failed.")


def fetch_days_rest_or_vision(symbol: str, interval: str, days: int) -> pd.DataFrame:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * 24 * 60 * 60 * 1000
    step_ms = 60_000 if interval == "1m" else 3_600_000

    rows = []
    cur = start_ms
    rest_blocked = False

    while cur < end_ms:
        try:
            batch = fetch_klines_batch({
                "symbol": symbol,
                "interval": interval,
                "startTime": cur,
                "endTime": end_ms,
                "limit": 1000,
            })
        except Exception:
            rest_blocked = True
            break

        if not batch:
            break
        rows.extend(batch)
        cur = batch[-1][0] + step_ms
        time.sleep(0.05)

    if rows and not rest_blocked:
        return pd.DataFrame(rows, columns=BINANCE_COLS)

    vision_df = fetch_days_vision_fallback(symbol, interval, days)
    if vision_df.empty:
        raise RuntimeError("REST blocked (451) and Vision daily archives unavailable.")
    return vision_df


def build_and_send_zip(chat_id: int | str, mode: str, symbol="BTCUSDT", interval="1m"):
    try:
        tg_api("sendMessage", {"chat_id": chat_id, "text": f"⏳ {mode} डेटा तैयार हो रहा है..."})

        if mode == "export_2026":
            parts = []
            for m in range(1, 13):
                try:
                    parts.append(fetch_month_vision(symbol, interval, 2026, m))
                except Exception:
                    continue
            if not parts:
                raise RuntimeError("2026 monthly archive not available yet.")
            full_df = pd.concat(parts, ignore_index=True)
            label = "2026_full_year"
        else:
            full_df = fetch_days_rest_or_vision(symbol, interval, 30)
            label = "1_month_30d"

        full_df["open_time"] = pd.to_numeric(full_df["open_time"], errors="coerce")
        full_df = full_df.dropna(subset=["open_time"]).drop_duplicates("open_time").sort_values("open_time")
        full_df["time_ist"] = (
            pd.to_datetime(full_df["open_time"], unit="ms", utc=True)
            .dt.tz_convert("Asia/Kolkata")
            .dt.strftime("%Y-%m-%d %H:%M:%S")
        )
        out_df = full_df[["time_ist", "open", "high", "low", "close", "volume", "trades"]]

        csv_path = EXPORT_DIR / f"{symbol}_{interval}_{label}.csv"
        zip_path = EXPORT_DIR / f"{symbol}_{interval}_{label}.zip"
        out_df.to_csv(csv_path, index=False)

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(csv_path, arcname=csv_path.name)

        size_mb = zip_path.stat().st_size / (1024 * 1024)
        if size_mb > 48:
            tg_api("sendMessage", {
                "chat_id": chat_id,
                "text": f"⚠️ फ़ाइल {size_mb:.1f} MB की बनी है (Telegram लिमिट ~50 MB)। कम दिन या 15m/1h चुनें।"
            })
            return

        with open(zip_path, "rb") as fp:
            res = tg_api(
                "sendDocument",
                payload={"chat_id": chat_id, "caption": f"✅ {symbol} {interval} ({label}) | Rows: {len(out_df)}"},
                files={"document": (zip_path.name, fp, "application/zip")},
            )
        res.raise_for_status()
        send_menu(chat_id, "1 महीने की फ़ाइल आ गई। आगे क्या निकालना है?")
    except Exception as e:
        tg_api("sendMessage", {"chat_id": chat_id, "text": f"❌ Export failed: {e}"})


@app.route("/")
def home():
    return "Telegram Candle Exporter Webhook Running."


@app.route("/set-webhook")
def set_webhook():
    public_url = request.args.get("url", "").rstrip("/")
    if not public_url or not BOT_TOKEN:
        return jsonify({"ok": False, "error": "Missing url query param or TELEGRAM_BOT_TOKEN"}), 400
    r = tg_api("setWebhook", {"url": f"{public_url}/webhook"})
    return jsonify(r.json())


@app.route("/webhook", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}

    if "message" in update:
        msg = update["message"]
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if text in ("/start", "/menu"):
            send_menu(chat_id)

    elif "callback_query" in update:
        cq = update["callback_query"]
        cq_id = cq["id"]
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        tg_api("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Export started..."})
        threading.Thread(target=build_and_send_zip, args=(chat_id, data), daemon=True).start()

    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=10000)
