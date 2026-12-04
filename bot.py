import os
import json
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone

# ================= НАСТРОЙКИ ПОРОГОВ =================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

BYBIT_BASE = "https://bybit.com"
MIN_VOL_24H = 15_000_000      # Минимальный 24ч оборот в USDT (отсекает тонкий неликвид)
RISK_USDT = 2.00              # Базовый риск на сделку в USDT (2% от 100 USDT)
COOLDOWN_SEC = 3600           # Антиспам: не чаще 1 сигнала по одной монете в час

# Пороги для режима 1: НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (паттерн CoinGlass MOVEUSDT)
ACCUM_MIN_CHG_24H = 4.0       # Рост за 24ч от +4% (монета в игре)
ACCUM_MAX_RANGE_1H = 2.8      # Узкая полка за последний час (размах <= 2.8%)
ACCUM_MAX_DROP_HIGH = 1.5     # Цена прижата к хаю (не ниже 1.5% от максимума 1ч)
ACCUM_MAX_FUNDING = -0.10     # Фандинг <= -0.10% (толпа в шортах)
ACCUM_MIN_OI_1H = 1.5         # Рост ОИ за час >= +1.5%
ACCUM_MAX_LS_RATIO = 0.85     # Соотношение счетов Long/Short <= 0.85 (перевес шортов)
ACCUM_MIN_SELL_PCT = 51.0     # Рыночные продажи >= 51% при удержании цены (поглощение)

# Пороги для режима 2: ИМПУЛЬСНЫЙ СКВИЗ (Шорт-сквиз / Лонг-сквиз)
SQZ_MIN_MOVE_15M = 1.4        # Минимальное движение за 15м (%)
SQZ_MAX_MOVE_15M = 5.0        # Верхний лимит (не догоняем уже улетевшую палку > 5%)
SQZ_MIN_VOL_MULT = 2.2        # Всплеск объёма 5м свечи к среднему (x2.2)
SQZ_MIN_OI_15M = 1.2          # Приток ОИ за 15м (%)
SQZ_MIN_DELTA_PCT = 56.0      # Перевес покупок (для лонга) или продаж (для шорта) >= 56%
SQZ_FUNDING_SHORT = -0.05     # Фандинг <= -0.05% для шорт-сквиза (если chg24 > 0)
SQZ_FUNDING_BOTTOM = -0.10    # Фандинг <= -0.10% для разворота с дна (если chg24 <= 0)
SQZ_FUNDING_LONG = 0.05       # Фандинг >= +0.05% для лонг-сквиза (шорт-сигнал)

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


def http_get(url: str, params: dict = None, timeout: int = 12):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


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


def get_tickers():
    r = http_get(f"{BYBIT_BASE}/v5/market/tickers", {"category": "linear"}, timeout=15)
    return r.get("result", {}).get("list", [])


def get_klines(symbol: str, interval: str = "5", limit: int = 20):
    params = {"category": "linear", "symbol": symbol, "interval": interval, "limit": limit}
    r = http_get(f"{BYBIT_BASE}/v5/market/kline", params, timeout=10)
    items = r.get("result", {}).get("list", [])
    return list(reversed(items))


def get_open_interest(symbol: str, interval: str = "5min", limit: int = 15):
    params = {"category": "linear", "symbol": symbol, "intervalTime": interval, "limit": limit}
    r = http_get(f"{BYBIT_BASE}/v5/market/open-interest", params, timeout=10)
    items = r.get("result", {}).get("list", [])
    return list(reversed(items))


def get_ls_ratio(symbol: str):
    params = {"category": "linear", "symbol": symbol, "period": "15min", "limit": 1}
    r = http_get(f"{BYBIT_BASE}/v5/market/account-ratio", params, timeout=10)
    items = r.get("result", {}).get("list", [])
    if not items:
        return None
    buy_r = float(items[0].get("buyRatio", 0.5))
    sell_r = float(items[0].get("sellRatio", 0.5))
    if sell_r == 0:
        return None
    return round(buy_r / sell_r, 2)


def get_recent_trades_delta(symbol: str, limit: int = 500):
    params = {"category": "linear", "symbol": symbol, "limit": limit}
    r = http_get(f"{BYBIT_BASE}/v5/market/recent-trade", params, timeout=10)
    trades = r.get("result", {}).get("list", [])
    if not trades:
        return 50.0, 50.0
    buy_vol = sum(float(t["size"]) for t in trades if t.get("side") == "Buy")
    sell_vol = sum(float(t["size"]) for t in trades if t.get("side") == "Sell")
    total = buy_vol + sell_vol
    if total == 0:
        return 50.0, 50.0
    return round(buy_vol / total * 100, 1), round(sell_vol / total * 100, 1)



def get_recent_trades_delta(symbol: str, limit: int = 500):
    url = f"{BYBIT_BASE}/v5/market/recent-trade"
    params = {"category": "linear", "symbol": symbol, "limit": limit}
    r = requests.get(url, params=params, timeout=10).json()
    trades = r.get("result", {}).get("list", [])
    if not trades:
        return 50.0, 50.0
    buy_vol = sum(float(t["size"]) for t in trades if t.get("side") == "Buy")
    sell_vol = sum(float(t["size"]) for t in trades if t.get("side") == "Sell")
    total = buy_vol + sell_vol
    if total == 0:
        return 50.0, 50.0
    return round(buy_vol / total * 100, 1), round(sell_vol / total * 100, 1)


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


def analyze_symbol(ticker: dict):
    symbol = ticker.get("symbol", "")
    if not symbol.endswith("USDT") or symbol in BLACKLIST:
        return

    now = time.time()
    if now - SENT_CACHE.get(symbol, 0) < COOLDOWN_SEC:
        return

    vol24 = float(ticker.get("turnover24h", 0))
    if vol24 < MIN_VOL_24H:
        return

    price = float(ticker.get("lastPrice", 0))
    chg24 = float(ticker.get("price24hPcnt", 0)) * 100
    funding_pct = float(ticker.get("fundingRate", 0)) * 100

    # Быстрый предварительный отбор по фандингу, чтобы не тратить лишние запросы к API
    is_short_bias = funding_pct <= SQZ_FUNDING_SHORT
    is_long_bias = funding_pct >= SQZ_FUNDING_LONG
    if not (is_short_bias or is_long_bias):
        return

    klines_5m = get_klines(symbol, "5", 35)
    if len(klines_5m) < 30:
        return

    closes = [float(k[4]) for k in klines_5m]
    highs = [float(k[2]) for k in klines_5m]
    lows = [float(k[3]) for k in klines_5m]
    vols = [float(k[5]) for k in klines_5m]

    oi_list = get_open_interest(symbol, "5min", 13)
    if len(oi_list) < 13:
        return
    oi_now = float(oi_list[-1]["openInterest"])
    oi_15m_ago = float(oi_list[-4]["openInterest"])
    oi_1h_ago = float(oi_list[0]["openInterest"])
    if oi_15m_ago == 0 or oi_1h_ago == 0:
        return

    oi_chg_15m = (oi_now - oi_15m_ago) / oi_15m_ago * 100
    oi_chg_1h = (oi_now - oi_1h_ago) / oi_1h_ago * 100
    # --- РЕЖИМ 1: НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (Консолидация у хая + шорты толпы) ---
    if chg24 >= ACCUM_MIN_CHG_24H and funding_pct <= ACCUM_MAX_FUNDING and oi_chg_1h >= ACCUM_MIN_OI_1H:
        high_1h = max(highs[-12:])
        low_1h = min(lows[-12:])
        range_1h = (high_1h - low_1h) / low_1h * 100 if low_1h > 0 else 999
        drop_from_high = (high_1h - price) / high_1h * 100 if high_1h > 0 else 999

        if range_1h <= ACCUM_MAX_RANGE_1H and drop_from_high <= ACCUM_MAX_DROP_HIGH:
            if check_ema_filter(closes, "LONG"):
                ls_ratio = get_ls_ratio(symbol)
                buy_pct, sell_pct = get_recent_trades_delta(symbol, 500)
                if ls_ratio is not None and ls_ratio <= ACCUM_MAX_LS_RATIO and sell_pct >= ACCUM_MIN_SELL_PCT:
                    sl_price = round(low_1h * 0.992, 6)
                    sl_pct = abs((price - sl_price) / price * 100)
                    if 1.5 <= sl_pct <= 5.0:
                        tp_price = round(price * (1 + (sl_pct * 2.5) / 100), 6)
                        pos_usdt = round(RISK_USDT / (sl_pct / 100), 2)
                        SENT_CACHE[symbol] = now
                        msg = (
                            f"🟡 <b>НАКОПЛЕНИЕ ПОД ШОРТ-СКВИЗ (ЛОНГ)</b>\n"
                            f"Монета: <b>{symbol}</b> | Оборот 24ч: <b>${vol24/1e6:.1f}M</b>\n"
                            f"Цена: <code>{price}</code> (24ч: {chg24:+.1f}%)\n"
                            f"Полка 1ч: <b>{range_1h:.2f}%</b> (до хая {drop_from_high:.2f}%)\n"
                            f"Фандинг: <b>{funding_pct:+.4f}%</b> | L/S Ratio: <b>{ls_ratio}</b>\n"
                            f"ОИ 1ч: <b>{oi_chg_1h:+.2f}%</b> | Поглощение продаж: <b>{sell_pct}%</b>\n"
                            f"---------------------------\n"
                            f"Лимитка в полке: <code>{round(low_1h * 1.002, 6)}</code>\n"
                            f"Стоп (SL): <code>{sl_price}</code> (-{sl_pct:.2f}%)\n"
                            f"Тейк (TP 2.5:1): <code>{tp_price}</code> (+{sl_pct*2.5:.2f}%)\n"
                            f"Объём под риск ${RISK_USDT}: <b>{pos_usdt} USDT</b>"
                        )
                        send_telegram(msg)
                        return

    # --- РЕЖИМ 2: ИМПУЛЬСНЫЙ СКВИЗ (15m пробой на объёме и ОИ) ---
    price_15m_ago = closes[-4]
    move_15m = (price - price_15m_ago) / price_15m_ago * 100
    avg_vol = sum(vols[-15:-1]) / 14
    cur_vol = max(vols[-2], vols[-1])
    vol_mult = cur_vol / avg_vol if avg_vol > 0 else 0

    if vol_mult < SQZ_MIN_VOL_MULT or oi_chg_15m < SQZ_MIN_OI_15M:
        return

    # 2A. Шорт-сквиз (Лонг)
    if SQZ_MIN_MOVE_15M <= move_15m <= SQZ_MAX_MOVE_15M:
        funding_ok = (chg24 > 0 and funding_pct <= SQZ_FUNDING_SHORT) or (
            chg24 <= 0 and funding_pct <= SQZ_FUNDING_BOTTOM
        )
        if funding_ok and check_ema_filter(closes, "LONG"):
            buy_pct, sell_pct = get_recent_trades_delta(symbol, 500)
            if buy_pct >= SQZ_MIN_DELTA_PCT:
                sl_price = round(min(lows[-3:]) * 0.993, 6)
                sl_pct = abs((price - sl_price) / price * 100)
                if 1.8 <= sl_pct <= 5.0:
                    tp_price = round(price * (1 + (sl_pct * 2.5) / 100), 6)
                    pos_usdt = round(RISK_USDT / (sl_pct / 100), 2)
                    SENT_CACHE[symbol] = now
                    msg = (
                        f"🟢 <b>ШОРТ-СКВИЗ ИМПУЛЬС (ЛОНГ)</b>\n"
                        f"Монета: <b>{symbol}</b> | Оборот 24ч: <b>${vol24/1e6:.1f}M</b>\n"
                        f"Цена: <code>{price}</code> (15м: <b>{move_15m:+.2f}%</b> | 24ч: {chg24:+.1f}%)\n"
                        f"Фандинг: <b>{funding_pct:+.4f}%</b> | ОИ 15м: <b>{oi_chg_15m:+.2f}%</b>\n"
                        f"Объём: <b>x{vol_mult:.1f}</b> (покупки <b>{buy_pct}%</b>)\n"
                        f"---------------------------\n"
                        f"Вход лимиткой (откат): <code>{round(price * 0.995, 6)}</code>\n"
                        f"Стоп (SL): <code>{sl_price}</code> (-{sl_pct:.2f}%)\n"
                        f"Тейк (TP 2.5:1): <code>{tp_price}</code> (+{sl_pct*2.5:.2f}%)\n"
                        f"Объём под риск ${RISK_USDT}: <b>{pos_usdt} USDT</b>"
                    )
                    send_telegram(msg)
                    return

    # 2B. Лонг-сквиз (Шорт)
    if -SQZ_MAX_MOVE_15M <= move_15m <= -SQZ_MIN_MOVE_15M:
        if funding_pct >= SQZ_FUNDING_LONG and check_ema_filter(closes, "SHORT"):
            buy_pct, sell_pct = get_recent_trades_delta(symbol, 500)
            if sell_pct >= SQZ_MIN_DELTA_PCT:
                sl_price = round(max(highs[-3:]) * 1.007, 6)
                sl_pct = abs((sl_price - price) / price * 100)
                if 1.8 <= sl_pct <= 5.0:
                    tp_price = round(price * (1 - (sl_pct * 2.5) / 100), 6)
                    pos_usdt = round(RISK_USDT / (sl_pct / 100), 2)
                    SENT_CACHE[symbol] = now
                    msg = (
                        f"🔴 <b>ЛОНГ-СКВИЗ ИМПУЛЬС (ШОРТ)</b>\n"
                        f"Монета: <b>{symbol}</b> | Оборот 24ч: <b>${vol24/1e6:.1f}M</b>\n"
                        f"Цена: <code>{price}</code> (15м: <b>{move_15m:+.2f}%</b> | 24ч: {chg24:+.1f}%)\n"
                        f"Фандинг: <b>{funding_pct:+.4f}%</b> | ОИ 15м: <b>{oi_chg_15m:+.2f}%</b>\n"
                        f"Объём: <b>x{vol_mult:.1f}</b> (продажи <b>{sell_pct}%</b>)\n"
                        f"---------------------------\n"
                        f"Вход лимиткой (отскок): <code>{round(price * 1.005, 6)}</code>\n"
                        f"Стоп (SL): <code>{sl_price}</code> (-{sl_pct:.2f}%)\n"
                        f"Тейк (TP 2.5:1): <code>{tp_price}</code> (+{sl_pct*2.5:.2f}%)\n"
                        f"Объём под риск ${RISK_USDT}: <b>{pos_usdt} USDT</b>"
                    )
                    send_telegram(msg)


def run_scan():
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC] Запуск сканирования Bybit...")
    tickers = get_tickers()
    candidates = [
        t for t in tickers
        if t.get("symbol", "").endswith("USDT")
        and t.get("symbol", "") not in BLACKLIST
        and float(t.get("turnover24h", 0)) >= MIN_VOL_24H
    ]
    print(f"Монет с оборотом >= ${MIN_VOL_24H/1e6:.0f}M: {len(candidates)}")
    for t in candidates:
        try:
            analyze_symbol(t)
            time.sleep(0.12)
        except Exception as e:
            print(f"Ошибка {t.get('symbol')}: {e}")


if __name__ == "__main__":
    run_scan()




















































