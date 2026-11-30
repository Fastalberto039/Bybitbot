import os
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")

MIRRORS = [
    "https://binance.com",
    "https://binance.com",
    "https://binance.com",
]

RANK_START = 15
RANK_END = 220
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


def send_telegram(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("Нет TG_TOKEN или TG_CHAT_ID")
        return False
    url = f"https://telegram.org{TG_TOKEN}/sendMessage"
    payload = json.dumps({
        "chat_id": TG_CHAT_ID,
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

    # Берём последнюю закрытую свечу (-2), чтобы не ловить незакрытый шум
    k = klines[-2]
    prev_ks = klines[-22:-2]

    o = float(k[1])
    h = float(k[2])
    l = float(k[3])
    c = float(k[4])
    vol = float(k[7])       # объём в USDT
    taker_buy = float(k[10])  # рыночные покупки в USDT

    if vol <= 0 or o <= 0 or h <= l:
        return symbol, None

    avg_vol = sum(float(x[7]) for x in prev_ks) / len(prev_ks)
    if avg_vol <= 0:
        return symbol, None

    ratio = vol / avg_vol
    if ratio < 3.5:
        return symbol, None

    buy_pct = (taker_buy / vol) * 100.0
    sell_pct = 100.0 - buy_pct
    candle_chg = ((c - o) / o) * 100.0

    # Положение цены внутри суточного диапазона (0% = 24h Low, 100% = 24h High)
    hi24 = info_24h["high24"]
    lo24 = info_24h["low24"]
    range24 = hi24 - lo24
    if range24 <= 0:
        return symbol, None
    pos_in_24h = ((c - lo24) / range24) * 100.0

    # Проверка Открытого Интереса (OI)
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

    # 1. КРУПНЫЙ ИГРОК У ДНА (ЛОНГ): цена в нижней трети диапазона 24ч (< 35%),
    # аномальный объём x3.5+, агрессия покупок >= 60%, приток ОИ >= +0.5% и нет улёта > 1.5%
    if (
        pos_in_24h <= 35.0
        and buy_pct >= 60.0
        and oi_chg >= 0.5
        and -0.3 <= candle_chg <= 1.5
        and (c >= o or lower_wick >= 0.45)
    ):
        direction = "LONG"
        setup_name = "🟢 ЛОНГ · Крупный игрок у дна"

    # 2. КРУПНЫЙ ИГРОК У ПОТОЛКА (ШОРТ): цена в верхней трети диапазона 24ч (> 65%),
    # аномальный объём x3.5+, агрессия продаж >= 60%, приток ОИ >= +0.5% и нет обвала > 1.5%
    elif (
        pos_in_24h >= 65.0
        and sell_pct >= 60.0
        and oi_chg >= 0.5
        and -1.5 <= candle_chg <= 0.3
        and (c <= o or upper_wick >= 0.45)
    ):
        direction = "SHORT"
        setup_name = "🔴 ШОРТ · Крупный игрок у потолка"

    if not direction:
        return symbol, None

    # Системный расчёт под широкий стоп 4.0% (как в примере LIT) и риск $2.20
    sl_pct = 4.0
    pos_usdt = round(RISK_USDT / (sl_pct / 100.0), 1)  # ровно $55 USDT под риск $2.20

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













