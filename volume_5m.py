import os
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

RAW_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if "/bot" in RAW_TOKEN:
    RAW_TOKEN = RAW_TOKEN.split("/bot", 1).pop(1).split("/", 1).pop(0).strip()
TG_TOKEN = RAW_TOKEN
TG_CHAT_ID = os.getenv("CHAT_ID", "").strip()



MIRRORS = [
    "https://binance.com",
    "https://binance.com",
    "https://binance.com",
]

RANK_START = 15
RANK_END = 500
MAX_WORKERS = 12
CACHE_FILE = "sent_cache.json"
COOLDOWN_SEC = 1800
RISK_USDT = 2.20


def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_cache(cache):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception:
        pass


def fetch_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


import re

def send_telegram(text):
    raw_token = os.getenv("BOT_TOKEN", "")
    m = re.search(r"(\d+:[A-Za-z0-9_-]+)", raw_token)
    token = m.group(1) if m else ""
    chat_id = os.getenv("CHAT_ID", "").strip()

    if not token or not chat_id:
        print(f"Ошибка токена/чата. Длина BOT_TOKEN: {len(raw_token)}")
        return False

    url = f"https://telegram.org{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print("Ошибка Telegram:", e)
        return False



def get_working_mirror_and_symbols():
    for base_url in MIRRORS:
        try:
            tickers = fetch_json(f"{base_url}/fapi/v1/ticker/24hr", timeout=6)
            if not isinstance(tickers, list):
                continue
            usdt_pairs = [
                t for t in tickers
                if t.get("symbol", "").endswith("USDT")
                and "_" not in t.get("symbol", "")
                and float(t.get("quoteVolume") or 0) > 3_000_000
            ]
            usdt_pairs.sort(key=lambda x: float(x.get("quoteVolume") or 0), reverse=True)
            tickers_map = {}
            for t in usdt_pairs[RANK_START:RANK_END]:
                sym = t["symbol"]
                tickers_map[sym] = {
                    "high24": float(t.get("highPrice") or 0),
                    "low24": float(t.get("lowPrice") or 0),
                    "chg24": float(t.get("priceChangePercent") or 0),
                }
            print(f"Mirror OK: {base_url} | Монет в сканере: {len(tickers_map)}")
            return base_url, tickers_map
        except Exception:
            continue
    raise RuntimeError("Не удалось подключиться ни к одному зеркалу Binance")


def check_binance_symbol(base_url, symbol, info_24h, last_sent_ts, now):
    if now - last_sent_ts < COOLDOWN_SEC:
        return symbol, None

    klines = fetch_json(f"{base_url}/fapi/v1/klines?symbol={symbol}&interval=5m&limit=25", timeout=6)
    if not isinstance(klines, list) or len(klines) < 22:
        return symbol, None

    k = klines[-2]
    prev_ks = klines[-22:-2]

    _, o_s, h_s, l_s, c_s, _, _, vol_s, _, _, taker_s, _ = k
    o, h, l, c, vol, taker_buy = map(float, (o_s, h_s, l_s, c_s, vol_s, taker_s))

    if vol <= 0 or o <= 0 or h <= l:
        return symbol, None

    prev_vols = [float(v) for _, _, _, _, _, _, _, v, *_ in prev_ks]
    avg_vol = sum(prev_vols) / len(prev_vols)
    if avg_vol <= 0:
        return symbol, None

    ratio = vol / avg_vol
    if ratio < 2.4:
        return symbol, None

    buy_pct = (taker_buy / vol) * 100.0
    sell_pct = 100.0 - buy_pct
    candle_chg = ((c - o) / o) * 100.0

    hi24 = info_24h["high24"]
    lo24 = info_24h["low24"]
    range24 = hi24 - lo24
    if range24 <= 0:
        return symbol, None
    pos_in_24h = ((c - lo24) / range24) * 100.0

    oi_data = fetch_json(
        f"{base_url}/futures/data/openInterestHist?symbol={symbol}&period=5m&limit=4",
        timeout=6,
    )
    if not isinstance(oi_data, list) or len(oi_data) < 3:
        return symbol, None
    oi_now = float(oi_data[-1]["sumOpenInterestValue"])
    oi_prev = float(oi_data[-3]["sumOpenInterestValue"])
    oi_chg = ((oi_now - oi_prev) / oi_prev * 100.0) if oi_prev > 0 else 0.0

    full_range = h - l
    lower_wick = (min(o, c) - l) / full_range
    upper_wick = (h - max(o, c)) / full_range

    direction = None
    setup_name = ""

    if (
        pos_in_24h <= 45.0
        and buy_pct >= 58.0
        and oi_chg >= 0.25
        and -0.3 <= candle_chg <= 2.2
        and (c >= o or lower_wick >= 0.40)
    ):
        direction = "LONG"
        setup_name = "🟢 ЛОНГ · Крупный игрок у дна"
    elif (
        pos_in_24h >= 55.0
        and sell_pct >= 58.0
        and oi_chg >= 0.25
        and -2.2 <= candle_chg <= 0.3
        and (c <= o or upper_wick >= 0.40)
    ):
        direction = "SHORT"
        setup_name = "🔴 ШОРТ · Крупный игрок у потолка"

    if not direction:
        return symbol, None

    sl_pct = 4.0
    pos_usdt = round(RISK_USDT / (sl_pct / 100.0), 1)

    if direction == "LONG":
        sl = round(c * 0.96, 6)
        tp1 = round(c * 1.03, 6)
        tp2 = round(c * 1.06, 6)
        aggr_str = f"покупки {buy_pct:.0f}%"
    else:
        sl = round(c * 1.04, 6)
        tp1 = round(c * 0.97, 6)
        tp2 = round(c * 0.94, 6)
        aggr_str = f"продажи {sell_pct:.0f}%"

    msg = (
        f"<b>{setup_name}</b>\n"
        f"🪙 Монета: <b>{symbol}</b> | вход <code>{c}</code>\n"
        f"📍 Позиция в 24ч диапазоне: <b>{pos_in_24h:.0f}%</b> (24ч: {info_24h['chg24']:+.1f}%)\n"
        f"📊 Объём 5m: <b>x{ratio:.1f}</b> (${vol:,.0f} / ср. ${avg_vol:,.0f}) | Свеча: {candle_chg:+.2f}%\n"
        f"⚖️ Агрессия: <b>{aggr_str}</b> | 📈 ОИ (15m): <b>{oi_chg:+.2f}%</b>\n\n"
        f"📐 <b>План (риск ${RISK_USDT:.2f} → позиция ~${pos_usdt} USDT):</b>\n"
        f"• Стоп: <code>{sl}</code> (-4.0%)\n"
        f"• Тейк 1: <code>{tp1}</code> (+3.0% — 50%, затем стоп в БУ)\n"
        f"• Тейк 2: <code>{tp2}</code> (+6.0% — остаток 50%)"
    )
    return symbol, msg


def main():
    t0 = time.time()
    now = int(time.time())
    cache = load_cache()
    cache = {k: v for k, v in cache.items() if now - v < COOLDOWN_SEC * 2}

    base_url, tickers_map = get_working_mirror_and_symbols()
    alerts = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(check_binance_symbol, base_url, sym, tickers_map[sym], cache.get(sym, 0), now): sym
            for sym in tickers_map
        }
        for fut in as_completed(futures):
            try:
                sym, msg = fut.result()
                if msg:
                    alerts.append((sym, msg))
            except Exception:
                continue

    for sym, msg in alerts[:5]:
        if send_telegram(msg):
            cache[sym] = now
            time.sleep(0.3)

    save_cache(cache)
    elapsed = time.time() - t0
    print(f"Готово за {elapsed:.1f}с | Проверено: {len(tickers_map)} | Сигналов: {len(alerts)}")


if __name__ == "__main__":
    main()















