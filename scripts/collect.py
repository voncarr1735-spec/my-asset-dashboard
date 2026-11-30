"""
국내·미국 주식 시세, 도미노 스타일 월별 배당 스케줄(과거 동월 예상 -> 실제 확정 자동 교체),
원/달러 환율, 그리고 QQQ SMA200 ±2% (TQQQ–SPYM–SGOV) 추세매매 신호 수집기.

- 기본 수집: yfinance + 공식 무료 환율 API (Frankfurter / open.er-api)
- 선택 업그레이드: KIS_APP_KEY / KIS_APP_SECRET 설정 시 한국투자증권 공식 시세 보강
- 선택 알림: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 설정 시 200일선 시그널 전송 (없어도 대시보드 100% 독립 동작)
- 오프라인 테스트: `python scripts/collect.py --demo`
"""

from __future__ import annotations

import argparse
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "docs"
CONFIG_DIR = ROOT / "config"
TICKERS_CATALOG_PATH = DOCS_DIR / "tickers.json"
TRACKED_PATH = CONFIG_DIR / "tracked_tickers.json"
OUTPUT_PATH = DOCS_DIR / "data.json"

KST = timezone(timedelta(hours=9))


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def build_catalog_lookup() -> dict[str, dict[str, Any]]:
    raw = load_json(TICKERS_CATALOG_PATH)
    lookup: dict[str, dict[str, Any]] = {}
    for market in ("kr", "us"):
        for item in raw.get(market, []):
            entry = dict(item)
            entry["market"] = market.upper()
            lookup[entry["ticker"].upper()] = entry
    return lookup


def fetch_usd_krw() -> dict[str, Any]:
    """공식 무료 환율 API 우선 조회 (Frankfurter -> open.er-api -> yfinance)."""
    try:
        r = requests.get("https://api.frankfurter.app/latest?from=USD&to=KRW", timeout=10)
        if r.ok:
            j = r.json()
            return {"rate": round(float(j["rates"]["KRW"]), 2), "source": "Frankfurter(ECB)", "date": j.get("date", "")}
    except Exception:
        pass

    try:
        r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=10)
        if r.ok:
            j = r.json()
            return {"rate": round(float(j["rates"]["KRW"]), 2), "source": "open.er-api", "date": j.get("time_last_update_utc", "")[:16]}
    except Exception:
        pass

    try:
        import yfinance as yf

        hist = yf.Ticker("KRW=X").history(period="5d")
        if not hist.empty:
            return {"rate": round(float(hist["Close"].dropna().iloc[-1]), 2), "source": "yfinance(KRW=X)", "date": str(hist.index[-1].date())}
    except Exception:
        pass

    return {"rate": 1395.0, "source": "fallback", "date": datetime.now(KST).strftime("%Y-%m-%d")}


def calc_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    return round(100.0 - (100.0 / (1.0 + avg_gain / avg_loss)), 1)


def calc_ann_vol(closes: list[float], window: int = 20) -> float:
    if len(closes) < window + 1:
        return 20.0
    recent = closes[-(window + 1) :]
    rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent)) if recent[i - 1] > 0]
    if len(rets) < 2:
        return 20.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return round(math.sqrt(var) * math.sqrt(252) * 100.0, 1)


def infer_div_freq(months: list[int]) -> str:
    n = len(months)
    if n == 0:
        return "무배당"
    if n >= 10:
        return "월배당"
    if n >= 3:
        return "분기"
    if n == 2:
        return "반기"
    return "연배당"


def build_domino_schedule(divs_series: Any, market: str, fallback_annual: float, fallback_months: list[int]) -> tuple[float, list[int], dict[str, dict[str, Any]]]:
    """
    도미노(DOMINO) 앱 방식 월별 배당 스케줄 생성:
    - 올해 이미 지급/공시된 월: status = 'actual' (실제 확정)
    - 앞으로 남은 월: 작년 동월 실제 지급액으로 선기록, status = 'estimated' (과거 동월 예상)
    """
    now = datetime.now(KST)
    cur_year = now.year
    cur_month = now.month
    decimals = 4 if market == "US" else 0
    schedule: dict[str, dict[str, Any]] = {}

    if divs_series is not None and not divs_series.empty:
        # 최근 15개월 이력 순회
        cutoff = divs_series.index[-1] - timedelta(days=460)
        recent = divs_series[divs_series.index >= cutoff]
        by_ym: dict[tuple[int, int], float] = {}
        for ts, val in recent.items():
            v = float(val)
            if v <= 0:
                continue
            key = (int(ts.year), int(ts.month))
            by_ym[key] = by_ym.get(key, 0.0) + v

        # 1~12월 매핑: 올해 실적 우선(actual), 없으면 작년 동월(estimated)
        for m in range(1, 13):
            if (cur_year, m) in by_ym:
                schedule[str(m)] = {"amt": round(by_ym[(cur_year, m)], decimals), "status": "actual", "ref": f"{cur_year}.{m:02d}"}
            elif (cur_year - 1, m) in by_ym:
                status = "estimated" if m >= cur_month else "actual"
                schedule[str(m)] = {"amt": round(by_ym[(cur_year - 1, m)], decimals), "status": status, "ref": f"{cur_year - 1}.{m:02d}"}

    if not schedule and fallback_annual > 0 and fallback_months:
        per_pay = fallback_annual / len(fallback_months)
        for m in fallback_months:
            schedule[str(m)] = {
                "amt": round(per_pay, decimals),
                "status": "actual" if m < cur_month else "estimated",
                "ref": "동월추정",
            }

    months = sorted(int(k) for k in schedule.keys())
    annual = round(sum(v["amt"] for v in schedule.values()), decimals)
    return annual, months, schedule


def get_kis_token() -> str | None:
    app_key = os.getenv("KIS_APP_KEY", "").strip()
    app_secret = os.getenv("KIS_APP_SECRET", "").strip()
    if not app_key or not app_secret:
        return None
    try:
        r = requests.post(
            "https://openapi.koreainvestment.com:9443/oauth2/tokenP",
            json={"grant_type": "client_credentials", "appkey": app_key, "appsecret": app_secret},
            timeout=10,
        )
        if r.ok:
            return r.json().get("access_token")
    except Exception:
        pass
    return None


def fetch_kis_kr_price(token: str, ticker: str) -> tuple[float, float] | None:
    try:
        r = requests.get(
            "https://openapi.koreainvestment.com:9443/uapi/domestic-stock/v1/quotations/inquire-price",
            headers={
                "content-type": "application/json",
                "authorization": f"Bearer {token}",
                "appkey": os.getenv("KIS_APP_KEY", ""),
                "appsecret": os.getenv("KIS_APP_SECRET", ""),
                "tr_id": "FHKST01010100",
            },
            params={"fid_cond_mrkt_div_code": "J", "fid_input_iscd": ticker},
            timeout=10,
        )
        if r.ok:
            out = r.json().get("output", {})
            price = float(out.get("stck_prpr", 0))
            day_pct = float(out.get("prdy_ctrt", 0))
            if price > 0:
                return price, day_pct
    except Exception:
        pass
    return None


def fetch_quote_yf(ticker: str, market: str, meta: dict[str, Any], kis_token: str | None) -> dict[str, Any] | None:
    import yfinance as yf

    yf_symbol = meta.get("yf") or (f"{ticker}.KS" if market == "KR" else ticker)
    symbols_to_try = [yf_symbol]
    if market == "KR" and yf_symbol.endswith(".KS"):
        symbols_to_try.append(f"{ticker}.KQ")
    if ticker == "SPYM":
        symbols_to_try.append("SPLG")

    hist = None
    tk_obj = None
    used_symbol = yf_symbol
    for sym in symbols_to_try:
        try:
            obj = yf.Ticker(sym)
            h = obj.history(period="1y", auto_adjust=False)
            if h is not None and not h.empty and len(h["Close"].dropna()) >= 2:
                hist = h
                tk_obj = obj
                used_symbol = sym
                break
        except Exception:
            continue

    if hist is None or tk_obj is None:
        return None

    closes = [float(x) for x in hist["Close"].dropna().tolist()]
    price = closes[-1]
    prev_close = closes[-2]
    day_pct = round(((price - prev_close) / prev_close) * 100.0, 2) if prev_close > 0 else 0.0
    source = f"yfinance({used_symbol})"

    if market == "KR" and kis_token:
        kis_res = fetch_kis_kr_price(kis_token, ticker)
        if kis_res:
            price, day_pct = kis_res
            source = "KIS Open API"

    divs_series = None
    try:
        divs_series = tk_obj.dividends
    except Exception:
        pass

    annual_div, div_months, div_schedule = build_domino_schedule(
        divs_series, market, float(meta.get("estDiv", 0)), list(meta.get("divMonths", []))
    )

    # 종목명이 없으면 Yahoo 정보에서 보완
    name = meta.get("name") or ticker
    if name == ticker:
        try:
            info_name = tk_obj.info.get("shortName") or tk_obj.info.get("longName")
            if info_name:
                name = str(info_name)[:36]
        except Exception:
            pass

    return {
        "ticker": ticker,
        "market": market,
        "name": name,
        "sector": meta.get("sector", "국내주식" if market == "KR" else "미국주식"),
        "price": round(price, 2 if market == "US" else 0),
        "prev_close": round(prev_close, 2 if market == "US" else 0),
        "day_pct": day_pct,
        "div_annual": annual_div,
        "div_yield": round((annual_div / price) * 100.0, 2) if price > 0 else 0.0,
        "div_months": div_months,
        "div_schedule": div_schedule,
        "div_freq": infer_div_freq(div_months) if div_months else meta.get("divFreq", "무배당"),
        "low_52": round(min(closes), 2 if market == "US" else 0),
        "high_52": round(max(closes), 2 if market == "US" else 0),
        "rsi": calc_rsi(closes, 14),
        "vol_20": calc_ann_vol(closes, 20),
        "isa_eligible": bool(meta.get("isaEligible", market == "KR")),
        "leverage": int(meta.get("leverage", 1)),
        "nasdaq_exposure": bool(meta.get("nasdaqExposure", False)),
        "source": source,
    }


def compute_qqq_sma200() -> dict[str, Any] | None:
    import yfinance as yf

    hist = yf.Ticker("QQQ").history(period="2y", auto_adjust=False)
    if hist is None or hist.empty or len(hist) < 205:
        return None

    df = hist[["Close"]].dropna().copy()
    df["SMA200"] = df["Close"].rolling(200).mean()
    df = df.dropna()
    if df.empty:
        return None

    latest = df.iloc[-1]
    close = round(float(latest["Close"]), 2)
    sma200 = round(float(latest["SMA200"]), 2)
    upper = round(sma200 * 1.02, 2)
    lower = round(sma200 * 0.98, 2)
    dist_sma = round(((close - sma200) / sma200) * 100.0, 2)
    dist_upper = round(((close - upper) / upper) * 100.0, 2)
    dist_lower = round(((close - lower) / lower) * 100.0, 2)

    zone = "ABOVE_UPPER" if close > upper else ("BELOW_LOWER" if close < lower else "IN_BAND")
    above_now = close >= sma200
    streak = 0
    for _, row in df.iloc[::-1].iterrows():
        if (float(row["Close"]) >= float(row["SMA200"])) == above_now:
            streak += 1
        else:
            break

    history = [
        {"d": idx.strftime("%y.%m.%d"), "c": round(float(row["Close"]), 2), "s": round(float(row["SMA200"]), 2)}
        for idx, row in df.tail(120).iterrows()
    ]
    return {
        "as_of": df.index[-1].strftime("%Y-%m-%d"),
        "qqq_close": close,
        "sma200": sma200,
        "upper_band": upper,
        "lower_band": lower,
        "dist_sma_pct": dist_sma,
        "dist_upper_pct": dist_upper,
        "dist_lower_pct": dist_lower,
        "zone": zone,
        "above_sma200": above_now,
        "streak_days": streak,
        "history": history,
    }


def send_telegram_signal(data: dict[str, Any]) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    s = data.get("sma200_signal") or {}
    fx = data.get("fx", {}).get("usd_krw", 0)
    zone_map = {
        "ABOVE_UPPER": "🟢 매수/보유 구간 (200일선 +2% 돌파)",
        "IN_BAND": "🟡 관망 구간 (200일선 ±2% 안쪽)",
        "BELOW_LOWER": "🔴 안전 대기 구간 (SGOV 100%)",
    }
    text = (
        f"<b>📈 내 자산 · QQQ 200일선 시그널</b>\n"
        f"<i>{data.get('updated_kst', '')} · USD/KRW {fx:,.1f}원</i>\n\n"
        f"<blockquote expandable>"
        f"<b>🎯 QQQ 200일선 신호 ({s.get('as_of', '-')})</b>\n"
        f"• 오늘 판단: <b>{zone_map.get(s.get('zone', ''), '-')}</b>\n"
        f"• QQQ 종가: <b>${s.get('qqq_close', 0):,.2f}</b> (200일선 대비 {s.get('dist_sma_pct', 0):+.2f}%)\n"
        f"• 매수선(+2%): ${s.get('upper_band', 0):,.2f} / 매도선(-2%): ${s.get('lower_band', 0):,.2f}\n"
        f"</blockquote>"
    )
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    dashboard_url = os.getenv("DASHBOARD_URL", "").strip()
    if dashboard_url:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "📊 웹 대시보드 열기", "url": dashboard_url}]]}
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=15)
    except Exception as exc:
        print(f"[WARN] Telegram notify failed: {exc}")


def generate_demo_data() -> dict[str, Any]:
    catalog = build_catalog_lookup()
    demo_prices = {
        "QQQ": (486.40, -0.62, 422.0, 538.5, 43.2, 21.4),
        "TQQQ": (61.80, -1.88, 41.2, 92.4, 41.5, 62.8),
        "QLD": (88.50, -1.24, 66.0, 114.2, 42.8, 42.1),
        "SPYM": (68.90, -0.25, 57.4, 72.8, 48.6, 14.2),
        "SGOV": (100.42, 0.02, 100.12, 100.78, 52.0, 0.4),
        "SCHD": (28.90, 0.45, 24.1, 29.7, 55.2, 11.8),
        "VOO": (542.10, -0.22, 455.0, 562.4, 49.0, 14.0),
        "NVDA": (142.80, 2.65, 75.6, 152.9, 64.5, 46.5),
        "AAPL": (231.40, -0.43, 164.1, 237.5, 52.4, 21.1),
        "MSFT": (424.60, 0.52, 366.5, 468.3, 50.8, 20.4),
        "O": (57.20, 0.35, 50.6, 64.8, 47.0, 16.5),
        "JEPI": (58.40, 0.18, 53.8, 60.1, 53.0, 9.8),
        "JEPQ": (55.10, -0.35, 48.2, 58.6, 48.0, 14.5),
        "TSLA": (338.20, 1.85, 138.8, 361.0, 66.0, 58.4),
        "AVGO": (176.50, 1.40, 119.5, 186.4, 59.2, 39.2),
        "005930": (68400, 1.94, 53000, 88800, 58.0, 24.8),
        "000660": (179500, -1.80, 144000, 248500, 44.5, 36.2),
        "360750": (21350, 0.71, 16200, 21800, 61.0, 13.2),
        "133690": (124800, -0.45, 98500, 136400, 46.0, 19.5),
        "458730": (12450, 0.40, 10600, 12780, 56.5, 11.4),
        "446720": (11920, 0.34, 10200, 12210, 55.8, 11.2),
        "088980": (11680, 0.17, 10950, 12900, 49.2, 10.6),
        "105560": (91400, 1.11, 61200, 98500, 57.4, 23.5),
        "161510": (14850, 0.54, 12100, 15400, 59.0, 12.8),
        "411060": (17920, 0.85, 12800, 18950, 60.5, 14.9),
    }
    quotes: dict[str, dict[str, Any]] = {}
    for tk, (p, dp, l52, h52, rsi, vol) in demo_prices.items():
        meta = catalog.get(tk, {"market": "US", "name": tk, "sector": "기타", "divFreq": "무배당", "divMonths": [], "estDiv": 0})
        market = meta["market"]
        annual, months, schedule = build_domino_schedule(None, market, float(meta.get("estDiv", 0)), list(meta.get("divMonths", [])))
        quotes[tk] = {
            "ticker": tk,
            "market": market,
            "name": meta["name"],
            "sector": meta.get("sector", "기타"),
            "price": p,
            "prev_close": round(p / (1 + dp / 100.0), 2 if market == "US" else 0),
            "day_pct": dp,
            "div_annual": annual,
            "div_yield": round((annual / p) * 100.0, 2) if p > 0 else 0.0,
            "div_months": months,
            "div_schedule": schedule,
            "div_freq": meta.get("divFreq", "무배당"),
            "low_52": l52,
            "high_52": h52,
            "rsi": rsi,
            "vol_20": vol,
            "isa_eligible": bool(meta.get("isaEligible", market == "KR")),
            "leverage": int(meta.get("leverage", 1)),
            "nasdaq_exposure": bool(meta.get("nasdaqExposure", False)),
            "source": "demo_seed",
        }

    history = []
    base_date = datetime(2026, 6, 12)
    for i in range(120):
        dt = base_date + timedelta(days=int(i * 1.43))
        sma = round(478.0 + i * 0.21, 2)
        c = round(sma + 14.0 + math.sin(i / 6.0) * 9.0 + i * 0.14, 2) if i < 85 else round(sma + 22.0 - (i - 85) * 1.25 + math.sin(i / 3.0) * 4.0, 2)
        history.append({"d": dt.strftime("%y.%m.%d"), "c": c, "s": sma})
    sma_last, close_last = 502.80, 486.40
    history[-1] = {"d": "26.11.27", "c": close_last, "s": sma_last}
    upper, lower = round(sma_last * 1.02, 2), round(sma_last * 0.98, 2)
    return {
        "schema_version": 2,
        "mode": "demo",
        "updated_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "fx": {"usd_krw": 1395.0, "source": "demo_seed", "date": "2026-11-30"},
        "quotes": quotes,
        "sma200_signal": {
            "as_of": "2026-11-27",
            "qqq_close": close_last,
            "sma200": sma_last,
            "upper_band": upper,
            "lower_band": lower,
            "dist_sma_pct": round(((close_last - sma_last) / sma_last) * 100.0, 2),
            "dist_upper_pct": round(((close_last - upper) / upper) * 100.0, 2),
            "dist_lower_pct": round(((close_last - lower) / lower) * 100.0, 2),
            "zone": "BELOW_LOWER",
            "above_sma200": False,
            "streak_days": 8,
            "history": history,
        },
    }


def collect_live() -> dict[str, Any]:
    catalog = build_catalog_lookup()
    tracked = load_json(TRACKED_PATH)
    fx = fetch_usd_krw()
    kis_token = get_kis_token()

    quotes: dict[str, dict[str, Any]] = {}
    targets: list[tuple[str, str]] = []
    for tk in tracked.get("core_strategy", []):
        targets.append((tk.upper(), "US"))
    for tk in tracked.get("kr", []):
        targets.append((tk.upper(), "KR"))
    for tk in tracked.get("us", []):
        targets.append((tk.upper(), "US"))

    seen = set()
    for tk, market in targets:
        if tk in seen:
            continue
        seen.add(tk)
        meta = catalog.get(tk, {"market": market, "name": tk})
        q = fetch_quote_yf(tk, market, meta, kis_token)
        if q:
            quotes[tk] = q
            print(f"[OK] {tk} ({market}): {q['price']} | div={q['div_annual']} ({len(q['div_months'])}개월)")
        else:
            print(f"[SKIP] {tk} ({market}): fetch failed")

    return {
        "schema_version": 2,
        "mode": "live",
        "updated_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "fx": {"usd_krw": fx["rate"], "source": fx["source"], "date": fx["date"]},
        "quotes": quotes,
        "sma200_signal": compute_qqq_sma200(),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    data = generate_demo_data() if args.demo else collect_live()
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DONE] Wrote {OUTPUT_PATH} ({len(data.get('quotes', {}))} tickers, mode={data['mode']})")
    if not args.demo:
        send_telegram_signal(data)


if __name__ == "__main__":
    main()
