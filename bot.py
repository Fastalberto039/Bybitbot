import os
import json
import time
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# ================= НАСТРОЙКИ ПОРОГОВ (BINANCE FUTURES) =================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

FAPI_BASES = ["https://binance.com", "https://binance.com", "https://binance.com"]
MIN_VOL_24H = 5_000_000       # Минимальный 24ч оборот в USDT (от $5M)
RISK_USDT = 2.00              # Базовый риск на сделку в USDT (2% от 100 USDT)
MAX_POS_USDT = 50.00          # Жёсткий потолок объёма позиции в USDT
COOLDOWN_SEC = 3600           # Антиспам: не чаще 1 сигнала по одной монете в час

# Режим 1: НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (паттерн CoinGlass MOVEUSDT)
# Режим 1: НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (паттерн CoinGlass MOVEUSDT)
ACCUM_MIN_CHG_24H = 3.0       # Рост за 24ч от +3%
ACCUM_MAX_RANGE_1H = 3.2      # Узкая полка за последний час (размах <= 3.2%)
ACCUM_MAX_DROP_HIGH = 1.8     # Цена прижата к хаю (не ниже 1.8% от максимума 1ч)
ACCUM_MAX_FUNDING = -0.02     # Фандинг <= -0.02% (уже ниже базового +0.01%)
ACCUM_MIN_OI_1H = -0.5        # Удержание ОИ после импульса (не сбрасывается)
ACCUM_MAX_LS_RATIO = 0.98     # Global Long/Short Account Ratio <= 0.98 (шортов больше лонгов)
ACCUM_MIN_SELL_PCT = 48.0     # Поглощение продаж от 48%

# Режим 2: ИМПУЛЬСНЫЙ СКВИЗ (Шорт-сквиз / Лонг-сквиз)
SQZ_MIN_MOVE_15M = 1.2        # Минимальное движение за 15м (%)
SQZ_MAX_MOVE_15M = 5.5        # Верхний лимит (не догоняем улетевшую свечу > 5.5%)
SQZ_MIN_VOL_MULT = 1.8        # Всплеск объёма 5м свечи к среднему (x1.8)
SQZ_MIN_OI_15M = 0.8          # Приток ОИ за 15м (%)
SQZ_MIN_DELTA_PCT = 53.5      # Перевес покупок или продаж тейкеров >= 53.5%
SQZ_FUNDING_SHORT = -0.01     # Фандинг <= -0.01% для шорт-сквиза (если chg24 > 0)
SQZ_FUNDING_BOTTOM = -0.05    # Фандинг <= -0.05% для разворота с дна (если chg24 <= 0)
SQZ_FUNDING_LONG = 0.035      # Фандинг >= +0.035% для лонг-сквиза (шорт-сигнал)


BLACKLIST = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "USDCUSDT"}
CACHE_FILE = "cooldown_cache.json"


def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_cache(cache: dict):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    except Exception as e:
        print(f"Ошибка сохранения кэша: {e}")


SENT_CACHE = load_cache()


def http_get(path: str, params: dict = None, timeout: int = 12):
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    for base in FAPI_BASES:
        url = f"{base}{path}{query}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8").strip()
                if raw.startswith("{") or raw.startswith("["):
                    return json.loads(raw)
        except Exception as e:
            print(f"Ошибка запроса {url}: {e}")
    return None


def send_telegram(text: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Нет TELEGRAM_TOKEN или TELEGRAM_CHAT_ID:\n", text)
        return
    url = f"https://telegram.org{TELEGRAM_TOKEN}/sendMessage"
    data = json.dumps({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as e:
        print(f"Ошибка отправки в Telegram: {e}")


def get_24h_tickers():
    data = http_get("/fapi/v1/ticker/24hr", timeout=15)
    return data if isinstance(data, list) else []


def get_funding_map():
    data = http_get("/fapi/v1/premiumIndex", timeout=15)
    if not isinstance(data, list):
        return {}
    res = {}
    for item in data:
        sym = item.get("symbol", "")
        if sym:
            res[sym] = float(item.get("lastFundingRate", 0)) * 100
    return res


def get_klines(symbol: str, interval: str = "5m", limit: int = 35):
    data = http_get("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit}, timeout=10)
    return data if isinstance(data, list) else []


def get_open_interest_hist(symbol: str, period: str = "5m", limit: int = 13):
    data = http_get(
        "/futures/data/openInterestHist",
        {"symbol": symbol, "period": period, "limit": limit},
        timeout=10,
    )
    return data if isinstance(data, list) else []


def get_ls_ratio(symbol: str):
    data = http_get(
        "/futures/data/globalLongShortAccountRatio",
        {"symbol": symbol, "period": "15m", "limit": 1},
        timeout=10,
    )
    if not isinstance(data, list) or not data:
        return None
    return round(float(data[-1].get("longShortRatio", 1.0)), 2)


def check_ema_filter(closes: list, direction: str) -> bool:
    if len(closes) < 28:
        return False

    def ema(data, period):
        k = 2 / (period + 1)
        val = sum(data[:period]) / period
        for price in data[period:]:
            val = price * k + val * (1 - k)
        return val

    price = closes[-1]
    e7 = ema(closes, 7)
    e14 = ema(closes, 14)
    e28 = ema(closes, 28)

    if direction == "LONG":
        return price > e7 and e7 >= e14 * 0.995 and price > e28
    else:
        return price < e7 and e7 <= e14 * 1.005 and price < e28
import threading
CACHE_LOCK = threading.Lock()


def analyze_symbol(ticker: dict, funding_pct: float):
    symbol = ticker.get("symbol", "")
    if not symbol.endswith("USDT") or symbol in BLACKLIST:
        return

    now = time.time()
    with CACHE_LOCK:
        if now - SENT_CACHE.get(symbol, 0) < COOLDOWN_SEC:
            return

    vol24 = float(ticker.get("quoteVolume", 0))
    if vol24 < MIN_VOL_24H:
        return

    price = float(ticker.get("lastPrice", 0))
    chg24 = float(ticker.get("priceChangePercent", 0))
    if price <= 0:
        return

    is_short_bias = funding_pct <= SQZ_FUNDING_SHORT
    is_long_bias = funding_pct >= SQZ_FUNDING_LONG
    if not (is_short_bias or is_long_bias):
        return

    klines_5m = get_klines(symbol, "5m", 35)
    if len(klines_5m) < 30:
        return

    closes = [float(k[4]) for k in klines_5m]
    highs = [float(k[2]) for k in klines_5m]
    lows = [float(k[3]) for k in klines_5m]
    vols = [float(k[5]) for k in klines_5m]
    taker_buys = [float(k[9]) for k in klines_5m]

    oi_list = get_open_interest_hist(symbol, "5m", 13)
    if len(oi_list) < 13:
        return
    oi_now = float(oi_list[-1].get("sumOpenInterest", 0))
    oi_15m_ago = float(oi_list[-4].get("sumOpenInterest", 0))
    oi_1h_ago = float(oi_list[0].get("sumOpenInterest", 0))
    if oi_15m_ago <= 0 or oi_1h_ago <= 0:
        return

    oi_chg_15m = (oi_now - oi_15m_ago) / oi_15m_ago * 100
    oi_chg_1h = (oi_now - oi_1h_ago) / oi_1h_ago * 100

    # --- РЕЖИМ 1: НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (паттерн CoinGlass MOVEUSDT) ---
    if chg24 >= ACCUM_MIN_CHG_24H and funding_pct <= ACCUM_MAX_FUNDING and oi_chg_1h >= ACCUM_MIN_OI_1H:
        high_1h = max(highs[-12:])
        low_1h = min(lows[-12:])
        range_1h = (high_1h - low_1h) / low_1h * 100 if low_1h > 0 else 999
        drop_from_high = (high_1h - price) / high_1h * 100 if high_1h > 0 else 999

        if range_1h <= ACCUM_MAX_RANGE_1H and drop_from_high <= ACCUM_MAX_DROP_HIGH:
            if check_ema_filter(closes, "LONG"):
                vol_1h = sum(vols[-12:])
                buy_1h = sum(taker_buys[-12:])
                sell_pct_1h = round((1 - buy_1h / vol_1h) * 100, 1) if vol_1h > 0 else 50.0
                ls_ratio = get_ls_ratio(symbol)

                if ls_ratio is not None and ls_ratio <= ACCUM_MAX_LS_RATIO and sell_pct_1h >= ACCUM_MIN_SELL_PCT:
                    sl_price = round(low_1h * 0.992, 6)
                    sl_pct = abs((price - sl_price) / price * 100)
                    if 1.5 <= sl_pct <= 5.0:
                        tp_price = round(price * (1 + (sl_pct * 2.5) / 100), 6)
                        pos_usdt = min(round(RISK_USDT / (sl_pct / 100), 2), MAX_POS_USDT)
                        with CACHE_LOCK:
                            SENT_CACHE[symbol] = now
                        msg = (
                            f"🟡 <b>НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (ЛОНГ)</b> [Binance]\n"
                            f"Монета: <b>{symbol}</b> | Оборот 24ч: <b>${vol24/1e6:.1f}M</b>\n"
                            f"Цена: <code>{price}</code> (24ч: {chg24:+.1f}%)\n"
                            f"Полка 1ч: <b>{range_1h:.2f}%</b> (до хая {drop_from_high:.2f}%)\n"
                            f"Фандинг: <b>{funding_pct:+.4f}%</b> | L/S Ratio: <b>{ls_ratio}</b>\n"
                            f"ОИ 1ч: <b>{oi_chg_1h:+.2f}%</b> | Поглощение продаж: <b>{sell_pct_1h}%</b>\n"
                            f"---------------------------\n"
                            f"Лимитка в полке: <code>{round(low_1h * 1.002, 6)}</code>\n"
                            f"Стоп (SL): <code>{sl_price}</code> (-{sl_pct:.2f}%)\n"
                            f"Тейк (TP 2.5:1): <code>{tp_price}</code> (+{sl_pct*2.5:.2f}%)\n"
                            f"Объём (лимит ${MAX_POS_USDT}): <b>{pos_usdt} USDT</b>"
                        )
                        send_telegram(msg)
                        return

    # --- РЕЖИМ 2: ИМПУЛЬСНЫЙ СКВИЗ (15m пробой на объёме и ОИ) ---
    price_15m_ago = closes[-4]
    move_15m = (price - price_15m_ago) / price_15m_ago * 100
    avg_vol = sum(vols[-15:-1]) / 14
    cur_idx = -2 if vols[-2] >= vols[-1] else -1
    cur_vol = vols[cur_idx]
    vol_mult = cur_vol / avg_vol if avg_vol > 0 else 0

    if vol_mult < SQZ_MIN_VOL_MULT or oi_chg_15m < SQZ_MIN_OI_15M or cur_vol <= 0:
        return

    buy_pct = round(taker_buys[cur_idx] / cur_vol * 100, 1)
    sell_pct = round(100.0 - buy_pct, 1)

    # 2A. Шорт-сквиз (Лонг)
    if SQZ_MIN_MOVE_15M <= move_15m <= SQZ_MAX_MOVE_15M:
        funding_ok = (chg24 > 0 and funding_pct <= SQZ_FUNDING_SHORT) or (
            chg24 <= 0 and funding_pct <= SQZ_FUNDING_BOTTOM
        )
        if funding_ok and check_ema_filter(closes, "LONG") and buy_pct >= SQZ_MIN_DELTA_PCT:
            sl_price = round(min(lows[-3:]) * 0.993, 6)
            sl_pct = abs((price - sl_price) / price * 100)
            if 1.8 <= sl_pct <= 5.0:
                tp_price = round(price * (1 + (sl_pct * 2.5) / 100), 6)
                pos_usdt = min(round(RISK_USDT / (sl_pct / 100), 2), MAX_POS_USDT)
                with CACHE_LOCK:
                    SENT_CACHE[symbol] = now
                msg = (
                    f"🟢 <b>ШОРТ-СКВИЗ ИМПУЛЬС (ЛОНГ)</b> [Binance]\n"
                    f"Монета: <b>{symbol}</b> | Оборот 24ч: <b>${vol24/1e6:.1f}M</b>\n"
                    f"Цена: <code>{price}</code> (15м: <b>{move_15m:+.2f}%</b> | 24ч: {chg24:+.1f}%)\n"
                    f"Фандинг: <b>{funding_pct:+.4f}%</b> | ОИ 15м: <b>{oi_chg_15m:+.2f}%</b>\n"
                    f"Объём: <b>x{vol_mult:.1f}</b> (покупки <b>{buy_pct}%</b>)\n"
                    f"---------------------------\n"
                    f"Вход лимиткой (откат): <code>{round(price * 0.995, 6)}</code>\n"
                    f"Стоп (SL): <code>{sl_price}</code> (-{sl_pct:.2f}%)\n"
                    f"Тейк (TP 2.5:1): <code>{tp_price}</code> (+{sl_pct*2.5:.2f}%)\n"
                    f"Объём (лимит ${MAX_POS_USDT}): <b>{pos_usdt} USDT</b>"
                )
                send_telegram(msg)
                return

    # 2B. Лонг-сквиз (Шорт)
    if -SQZ_MAX_MOVE_15M <= move_15m <= -SQZ_MIN_MOVE_15M:
        if funding_pct >= SQZ_FUNDING_LONG and check_ema_filter(closes, "SHORT") and sell_pct >= SQZ_MIN_DELTA_PCT:
            sl_price = round(max(highs[-3:]) * 1.007, 6)
            sl_pct = abs((sl_price - price) / price * 100)
            if 1.8 <= sl_pct <= 5.0:
                tp_price = round(price * (1 - (sl_pct * 2.5) / 100), 6)
                pos_usdt = min(round(RISK_USDT / (sl_pct / 100), 2), MAX_POS_USDT)
                with CACHE_LOCK:
                    SENT_CACHE[symbol] = now
                msg = (
                    f"🔴 <b>ЛОНГ-СКВИЗ ИМПУЛЬС (ШОРТ)</b> [Binance]\n"
                    f"Монета: <b>{symbol}</b> | Оборот 24ч: <b>${vol24/1e6:.1f}M</b>\n"
                    f"Цена: <code>{price}</code> (15м: <b>{move_15m:+.2f}%</b> | 24ч: {chg24:+.1f}%)\n"
                    f"Фандинг: <b>{funding_pct:+.4f}%</b> | ОИ 15м: <b>{oi_chg_15m:+.2f}%</b>\n"
                    f"Объём: <b>x{vol_mult:.1f}</b> (продажи <b>{sell_pct}%</b>)\n"
                    f"---------------------------\n"
                    f"Вход лимиткой (отскок): <code>{round(price * 1.005, 6)}</code>\n"
                    f"Стоп (SL): <code>{sl_price}</code> (-{sl_pct:.2f}%)\n"
                    f"Тейк (TP 2.5:1): <code>{tp_price}</code> (+{sl_pct*2.5:.2f}%)\n"
                    f"Объём (лимит ${MAX_POS_USDT}): <b>{pos_usdt} USDT</b>"
                )
                send_telegram(msg)


def run_scan():
    t0 = time.time()
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC] Запуск быстрого сканирования Binance Futures...")
    tickers = get_24h_tickers()
    funding_map = get_funding_map()
    candidates = [
        t for t in tickers
        if t.get("symbol", "").endswith("USDT")
        and t.get("symbol", "") not in BLACKLIST
        and float(t.get("quoteVolume", 0)) >= MIN_VOL_24H
    ]
    print(f"Монет с оборотом >= ${MIN_VOL_24H/1e6:.0f}M: {len(candidates)}")

    def worker(t):
        sym = t.get("symbol", "")
        try:
            analyze_symbol(t, funding_map.get(sym, 0.0))
        except Exception as e:
            print(f"Ошибка {sym}: {e}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        pool.map(worker, candidates)

    save_cache(SENT_CACHE)
    print(f"Сканирование завершено за {time.time() - t0:.2f} сек.")


if __name__ == "__main__":
    run_scan()





















































