import os
import json
import time
import asyncio
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from aiogram import Bot

BOT_TOKEN = "".join(os.getenv("BOT_TOKEN", "").split())
CHAT_ID = "".join(os.getenv("CHAT_ID", "").split())

BINANCE_MIRRORS = (
    "https://binance.com",
    "https://binance.com",
    "https://binance.com",
)

SHORT_SQUEEZE_MAX_FR = -0.05
LONG_SQUEEZE_MIN_FR = 0.05
MIN_OI_CHG_30M = 1.5
MIN_PRICE_CHG_15M = 1.2
MIN_VOL_RATIO = 2.0
MIN_VOL_24H = 3_000_000
COOLDOWN_SEC = 1800
RISK_USDT = 2.20
CACHE_FILE = "volume_cache.json"
MAX_WORKERS = 12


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


async def _send_async(text):
    bot = Bot(token=BOT_TOKEN)
    try:
        await bot.send_message(
            chat_id=CHAT_ID,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    finally:
        await bot.session.close()


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        print("Нет BOT_TOKEN или CHAT_ID")
        return False
    try:
        asyncio.run(_send_async(text))
        return True
    except Exception as e:
        print("Ошибка Telegram:", e)
        return False


def get_bybit_symbols():
    try:
        data = fetch_json("https://bybit.com", timeout=6)
        items = data.get("result", {}).get("list", ())
        return {
            x.get("symbol") for x in items
            if x.get("status") == "Trading" and x.get("quoteCoin") == "USDT"
        }
    except Exception as e:
        print("Не удалось получить список Bybit:", e)
        return set()


def get_candidates():
    bybit_syms = get_bybit_symbols()
    for base_url in BINANCE_MIRRORS:
        try:
            prem_list = fetch_json(f"{base_url}/fapi/v1/premiumIndex", timeout=6)
            tickers = fetch_json(f"{base_url}/fapi/v1/ticker/24hr", timeout=6)
            if not isinstance(prem_list, list) or not isinstance(tickers, list):
                continue

            ticker_map = {t.get("symbol"): t for t in tickers}
            candidates = {}

            for p in prem_list:
                sym = p.get("symbol", "")
                if not sym.endswith("USDT") or "_" in sym:
                    continue
                if bybit_syms and sym not in bybit_syms:
                    continue

                funding_pct = float(p.get("lastFundingRate") or 0) * 100.0
                if funding_pct <= SHORT_SQUEEZE_MAX_FR:
                    mode = "SHORT_SQUEEZE"
                elif funding_pct >= LONG_SQUEEZE_MIN_FR:
                    mode = "LONG_SQUEEZE"
                else:
                    continue

                t = ticker_map.get(sym)
                if not t:
                    continue

                vol24 = float(t.get("quoteVolume") or 0)
                chg24 = float(t.get("priceChangePercent") or 0)
                if vol24 < MIN_VOL_24H:
                    continue
                if mode == "SHORT_SQUEEZE" and chg24 <= 0:
                    continue

                candidates[sym] = {
                    "mode": mode,
                    "funding_pct": funding_pct,
                    "chg24": chg24,
                    "vol24": vol24,
                }

            print(f"Mirror OK: {base_url} | Кандидатов (шорт+лонг сквиз) на Bybit: {len(candidates)}")
            return base_url, candidates
        except Exception:
            continue
    raise RuntimeError("Не удалось подключиться к Binance")


def check_squeeze(base_url, sym, info, last_ts, now):
    if now - last_ts < COOLDOWN_SEC:
        return sym, None

    mode = info["mode"]
    klines = fetch_json(f"{base_url}/fapi/v1/klines?symbol={sym}&interval=5m&limit=25", timeout=6)
    if not isinstance(klines, list) or len(klines) < 22:
        return sym, None

    k_last = klines.pop()
    k_prev = klines.pop()
    k_15m_ago = klines.pop(-2)

    c_now = float(k_last[4])
    c_15m = float(k_15m_ago[1])
    if c_15m <= 0:
        return sym, None

    chg_15m = (c_now - c_15m) / c_15m * 100.0
    if mode == "SHORT_SQUEEZE" and chg_15m < MIN_PRICE_CHG_15M:
        return sym, None
    if mode == "LONG_SQUEEZE" and chg_15m > -MIN_PRICE_CHG_15M:
        return sym, None

    vol_last = float(k_last[7])
    vol_prev = float(k_prev[7])
    active_k = k_last if vol_last >= vol_prev else k_prev
    active_vol = float(active_k[7])

    hist_vols = [float(x[7]) for x in klines[-18:]]
    avg_vol = sum(hist_vols) / len(hist_vols) if hist_vols else 0
    if avg_vol <= 0:
        return sym, None

    vol_ratio = active_vol / avg_vol
    if vol_ratio < MIN_VOL_RATIO:
        return sym, None

    taker_buy = float(active_k[10])
    buy_pct = (taker_buy / active_vol * 100.0) if active_vol > 0 else 50.0
    sell_pct = 100.0 - buy_pct

    if mode == "SHORT_SQUEEZE" and buy_pct < 55.0:
        return sym, None
    if mode == "LONG_SQUEEZE" and sell_pct < 55.0:
        return sym, None

    oi_data = fetch_json(
        f"{base_url}/futures/data/openInterestHist?symbol={sym}&period=5m&limit=7",
        timeout=6,
    )
    if not isinstance(oi_data, list) or len(oi_data) < 7:
        return sym, None

    oi_vals = list(float(x.get("sumOpenInterestValue") or 0) for x in oi_data)
    oi_first = oi_vals.pop(0)
    oi_last = oi_vals.pop()
    oi_chg = ((oi_last - oi_first) / oi_first * 100.0) if oi_first > 0 else 0.0

    prev = oi_first
    growing_steps = 0
    for val in oi_vals:
        if val > prev:
            growing_steps += 1
        prev = val
    if oi_last > prev:
        growing_steps += 1

    if oi_chg < MIN_OI_CHG_30M or growing_steps < 4:
        return sym, None

    if mode == "SHORT_SQUEEZE":
        low_recent = min(float(x[3]) for x in klines[-6:])
        sl = round(min(low_recent * 0.996, c_now * 0.975), 6)
        sl_pct = max((c_now - sl) / c_now * 100.0, 1.0)
        pos_usdt = round(RISK_USDT / (sl_pct / 100.0), 1)
        tp1 = round(c_now * (1.0 + sl_pct * 2.0 / 100.0), 6)
        tp2 = round(c_now * (1.0 + sl_pct * 3.5 / 100.0), 6)

        msg = (
            f"🔥 <b>ШОРТ-СКВИЗ: РОСТ + ОИ + МИНУС ФАНДИНГ</b>\n"
            f"🪙 Монета: <b>{sym}</b> (🟢 ЛОНГ-ИМПУЛЬС)\n"
            f"💸 Фандинг: <b>{info['funding_pct']:+.4f}%</b> (шортисты платят!)\n"
            f"📈 Рост цены (15m): <b>+{chg_15m:.2f}%</b> (24ч: {info['chg24']:+.1f}%)\n"
            f"📊 ОИ (30m): <b>+{oi_chg:.2f}%</b> | Объём: <b>x{vol_ratio:.1f}</b> (покупки {buy_pct:.0f}%)\n"
            f"💡 <b>Действие:</b> Вход по тренду / на 30% откате свечи — толпа заперта в шортах и платит фандинг.\n"
            f"📐 <b>План (риск ${RISK_USDT:.2f} → ~{pos_usdt} USDT):</b>\n"
            f"• Вход: <code>{c_now}</code> | SL: <code>{sl}</code> (-{sl_pct:.2f}%)\n"
            f"• TP1 (50% в БУ): <code>{tp1}</code> | TP2: <code>{tp2}</code>"
        )
    else:
        high_recent = max(float(x[2]) for x in klines[-6:])
        sl = round(max(high_recent * 1.004, c_now * 1.025), 6)
        sl_pct = max((sl - c_now) / c_now * 100.0, 1.0)
        pos_usdt = round(RISK_USDT / (sl_pct / 100.0), 1)
        tp1 = round(c_now * (1.0 - sl_pct * 2.0 / 100.0), 6)
        tp2 = round(c_now * (1.0 - sl_pct * 3.5 / 100.0), 6)

        msg = (
            f"🩸 <b>ЛОНГ-СКВИЗ: ПАДЕНИЕ + ОИ + ПЛЮС ФАНДИНГ</b>\n"
            f"🪙 Монета: <b>{sym}</b> (🔴 ШОРТ-ИМПУЛЬС)\n"
            f"💸 Фандинг: <b>{info['funding_pct']:+.4f}%</b> (лонгисты перегреты и платят!)\n"
            f"📉 Падение цены (15m): <b>{chg_15m:.2f}%</b> (24ч: {info['chg24']:+.1f}%)\n"
            f"📊 ОИ (30m): <b>+{oi_chg:.2f}%</b> | Объём: <b>x{vol_ratio:.1f}</b> (продажи {sell_pct:.0f}%)\n"
            f"💡 <b>Действие:</b> Вход в шорт на 30% откате свечи — перегретые лонгисты заперты и льют по рынку.\n"
            f"📐 <b>План (риск ${RISK_USDT:.2f} → ~{pos_usdt} USDT):</b>\n"
            f"• Вход: <code>{c_now}</code> | SL: <code>{sl}</code> (-{sl_pct:.2f}%)\n"
            f"• TP1 (50% в БУ): <code>{tp1}</code> | TP2: <code>{tp2}</code>"
        )

    return sym, msg


def main():
    t0 = time.time()
    now = int(time.time())
    cache = load_cache()
    cache = {k: v for k, v in cache.items() if now - v < COOLDOWN_SEC * 2}

    base_url, candidates = get_candidates()
    alerts = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(check_squeeze, base_url, sym, info, cache.get(sym, 0), now): sym
            for sym, info in candidates.items()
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
    print(f"Готово за {elapsed:.1f}с | Кандидатов: {len(candidates)} | Сквиз-сигналов: {len(alerts)}")


if __name__ == "__main__":
    main()























