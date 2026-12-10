"""
국내·미국 주식 시세, 도미노 스타일 월별 배당 스케줄(과거 동월 예상 -> 실제 확정 자동 교체),
원/달러 환율, 그리고 QQQ SMA200 ±2% (TQQQ–SPYM–SGOV) 추세매매 신호 고속 병렬 수집기.

- 고속화: ThreadPoolExecutor(8스레드) 병렬 수집 + 느린 .info 호출 제거 (tickers_master.json 참조)
- 안정화: QQQ를 먼저 1회 받아 yfinance 세션을 초기화(동시 시작 충돌 방지)한 뒤 병렬 수집,
  종목별 최대 3회 재시도, 그래도 실패하면 직전 data.json 값을 유지(stale 표시)하고 실패 원인을 기록
- 환율: Yahoo 시장환율(KRW=X) -> Frankfurter(ECB) -> open.er-api -> 직전 값 순
- 선택 업그레이드: KIS_APP_KEY / KIS_APP_SECRET 설정 시 한국투자증권 공식 시세 보강
- 설정 점검: `python scripts/collect.py --check`
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "docs"
CONFIG_DIR = ROOT / "config"
TICKERS_CATALOG_PATH = DOCS_DIR / "tickers.json"
MASTER_CATALOG_PATH = DOCS_DIR / "tickers_master.json"
TRACKED_PATH = CONFIG_DIR / "tracked_tickers.json"
OUTPUT_PATH = DOCS_DIR / "data.json"
LONGTERM_PATH = DOCS_DIR / "longterm.json"  # 미래 자산 시뮬레이터용 10년 월간 수익률 (주 1회 갱신)
LONGTERM_MAX_AGE_DAYS = 6
LONGTERM_EXTRA = ["SPY", "SCHD", "GLD", "TLT"]  # 보유·관심 종목 외에 시뮬레이터에서 고를 수 있는 기본 비교 종목

KST = timezone(timedelta(hours=9))

# 재시도 간격(초): 1차 실패 후 0.7초, 2차 실패 후 1.8초 대기
RETRY_DELAYS = (0.7, 1.8)
FX_SANE_RANGE = (800.0, 2500.0)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def load_previous_output() -> dict[str, Any]:
    """직전 data.json (수집 실패 종목의 값을 유지하기 위한 용도)."""
    try:
        if OUTPUT_PATH.exists():
            prev = load_json(OUTPUT_PATH)
            if isinstance(prev, dict):
                return prev
    except Exception as exc:
        print(f"[WARN] previous data.json unreadable: {exc}")
    return {}


def _err_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}".replace("\n", " ")[:180]


def _sane_fx(rate: Any) -> bool:
    try:
        r = float(rate)
    except (TypeError, ValueError):
        return False
    return FX_SANE_RANGE[0] < r < FX_SANE_RANGE[1]


def build_catalog_lookup() -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    # 1) 전 종목 마스터 목록 먼저 로드 (종목명 빠른 조회용 -> 느린 yf.info 호출 제거)
    if MASTER_CATALOG_PATH.exists():
        try:
            mraw = load_json(MASTER_CATALOG_PATH)
            for row in mraw.get("items", []):
                if len(row) >= 3:
                    tk = str(row[0]).upper()
                    lookup[tk] = {
                        "ticker": tk,
                        "name": str(row[1]),
                        "market": str(row[2]).upper(),
                        "sector": str(row[3]) if len(row) > 3 else "",
                    }
        except Exception:
            pass
    # 2) 큐레이션 메타(섹터·배당월·레버리지 등) 덮어쓰기
    raw = load_json(TICKERS_CATALOG_PATH)
    for market in ("kr", "us"):
        for item in raw.get(market, []):
            entry = dict(item)
            entry["market"] = market.upper()
            lookup[entry["ticker"].upper()] = entry
    return lookup


def fetch_usd_krw(prev_fx: dict[str, Any] | None = None) -> dict[str, Any]:
    """원/달러 환율: 장중에도 움직이는 Yahoo 시장환율(KRW=X)을 우선 사용.

    ECB(Frankfurter)·open.er-api는 하루 1회 고시값이라 보조로만 사용하고,
    전부 실패하면 직전 data.json 환율을 유지한다.
    """
    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M")

    hist, _err = fetch_history_with_retry(["KRW=X"], period="5d", actions=False, attempts=2)
    if hist is not None:
        try:
            rate = float(hist["Close"].dropna().iloc[-1])
            if _sane_fx(rate):
                return {"rate": round(rate, 2), "source": "Yahoo 시장환율(KRW=X)", "date": now_str}
        except Exception:
            pass

    try:
        r = requests.get("https://api.frankfurter.app/latest?from=USD&to=KRW", timeout=8)
        if r.ok:
            j = r.json()
            rate = float(j["rates"]["KRW"])
            if _sane_fx(rate):
                return {"rate": round(rate, 2), "source": "Frankfurter(ECB 고시)", "date": j.get("date", "")}
    except Exception:
        pass

    try:
        r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=8)
        if r.ok:
            j = r.json()
            rate = float(j["rates"]["KRW"])
            if _sane_fx(rate):
                return {"rate": round(rate, 2), "source": "open.er-api(일 1회)", "date": j.get("time_last_update_utc", "")[:16]}
    except Exception:
        pass

    if prev_fx and _sane_fx(prev_fx.get("usd_krw")):
        src = str(prev_fx.get("source", "")).replace(" · 이전값", "")
        return {"rate": float(prev_fx["usd_krw"]), "source": f"{src} · 이전값", "date": prev_fx.get("date", "")}

    return {"rate": 1395.0, "source": "fallback", "date": now_str}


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


def build_domino_schedule(
    divs_series: Any, market: str, fallback_annual: float, fallback_months: list[int]
) -> tuple[float, list[int], dict[str, dict[str, Any]]]:
    now = datetime.now(KST)
    cur_year, cur_month = now.year, now.month
    decimals = 4 if market == "US" else 0
    schedule: dict[str, dict[str, Any]] = {}

    if divs_series is not None and not divs_series.empty:
        cutoff = divs_series.index[-1] - timedelta(days=460)
        recent = divs_series[divs_series.index >= cutoff]
        by_ym: dict[tuple[int, int], float] = {}
        for ts, val in recent.items():
            v = float(val)
            if v <= 0:
                continue
            key = (int(ts.year), int(ts.month))
            by_ym[key] = by_ym.get(key, 0.0) + v

        for m in range(1, 13):
            if (cur_year, m) in by_ym:
                # 올해 실제로 배당락이 지난 달 = 확정
                schedule[str(m)] = {"amt": round(by_ym[(cur_year, m)], decimals), "status": "actual", "ref": f"{cur_year}.{m:02d}"}
            elif (cur_year - 1, m) in by_ym:
                # 작년 동월 기준 예상. 2달 이상 지난 달인데도 올해 기록이 없으면 '올해 미지급' 표시
                # (직전 월은 ETF 분배금 데이터 반영 지연이 잦아 오탐 방지)
                entry: dict[str, Any] = {"amt": round(by_ym[(cur_year - 1, m)], decimals), "status": "estimated", "ref": f"{cur_year - 1}.{m:02d}"}
                if m < cur_month - 1:
                    entry["missed"] = True
                schedule[str(m)] = entry

    if not schedule and fallback_annual > 0 and fallback_months:
        # 실제 배당 기록이 없는 종목: 카탈로그 추정치이므로 전부 '예상'
        per_pay = fallback_annual / len(fallback_months)
        for m in fallback_months:
            schedule[str(m)] = {
                "amt": round(per_pay, decimals),
                "status": "estimated",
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
            timeout=8,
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
            timeout=8,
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


def fetch_history_with_retry(
    symbols: list[str], period: str, actions: bool = True, attempts: int = 3
) -> tuple[Any, str]:
    """후보 심볼을 순서대로 시도하고, 전부 실패하면 잠시 쉬었다가 다시 시도.

    반환: (history DataFrame 또는 None, 사용한 심볼 또는 마지막 실패 사유)
    한 바퀴에 모든 후보(.KS -> .KQ 등)를 먼저 돌기 때문에 코스닥 종목도 첫 바퀴에 바로 잡힌다.
    """
    import yfinance as yf

    reasons: dict[str, str] = {}
    for attempt in range(attempts):
        for sym in symbols:
            try:
                # actions=True: 1회 호출로 가격+배당을 동시에 받아 네트워크 왕복 절감
                h = yf.Ticker(sym).history(period=period, auto_adjust=False, actions=actions)
                if h is not None and not h.empty and len(h["Close"].dropna()) >= 1:
                    if attempt > 0:
                        print(f"[RETRY-OK] {sym} (attempt {attempt + 1})")
                    h.attrs["used_symbol"] = sym
                    return h, sym
                reasons[sym] = "빈 데이터(empty history)"
            except Exception as exc:
                reasons[sym] = _err_text(exc)
        if attempt < attempts - 1:
            time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
    reason = " / ".join(f"{s}: {r}" for s, r in reasons.items()) or "unknown"
    return None, reason


def fetch_quote_yf(
    ticker: str,
    market: str,
    meta: dict[str, Any],
    kis_token: str | None,
    preloaded_hist: Any = None,
) -> tuple[dict[str, Any] | None, str]:
    """반환: (시세 dict 또는 None, 실패 사유)."""
    yf_symbol = meta.get("yf") or (f"{ticker}.KS" if market == "KR" else ticker)
    symbols_to_try = [yf_symbol]
    if market == "KR" and yf_symbol.endswith(".KS"):
        symbols_to_try.append(f"{ticker}.KQ")
    if ticker == "SPYM":
        symbols_to_try.append("SPLG")

    if preloaded_hist is not None:
        hist = preloaded_hist
        used_symbol = preloaded_hist.attrs.get("used_symbol", yf_symbol)
    else:
        hist, used_or_reason = fetch_history_with_retry(symbols_to_try, period="15mo")
        if hist is None:
            return None, used_or_reason
        used_symbol = used_or_reason

    # 최근 1년 종가 기준 통계 (신규 상장 1일차 종목도 안전하게 처리)
    closes_1y = [float(x) for x in hist["Close"].dropna().tail(252).tolist()]
    price = closes_1y[-1]
    prev_close = closes_1y[-2] if len(closes_1y) >= 2 else price
    day_pct = round(((price - prev_close) / prev_close) * 100.0, 2) if prev_close > 0 else 0.0
    source = f"yfinance({used_symbol})"

    if market == "KR" and kis_token:
        kis_res = fetch_kis_kr_price(kis_token, ticker)
        if kis_res:
            price, day_pct = kis_res
            source = "KIS Open API"

    divs_series = None
    if "Dividends" in hist.columns:
        d = hist["Dividends"]
        divs_series = d[d > 0]

    annual_div, div_months, div_schedule = build_domino_schedule(
        divs_series, market, float(meta.get("estDiv", 0)), list(meta.get("divMonths", []))
    )

    # 배당락일 기록 (최근 15개월, 날짜 -> 1주당 배당금). 시세와 같은 데이터라 추가 호출 없음
    ex_dates: dict[str, float] = {}
    if divs_series is not None and not divs_series.empty:
        for ts, val in divs_series.items():
            v = float(val)
            if v > 0:
                k = str(ts.date())
                ex_dates[k] = round(ex_dates.get(k, 0.0) + v, 4 if market == "US" else 2)
    ex_next = fetch_next_ex_date(used_symbol) if (market == "US" and annual_div > 0) else None

    # 추가 네트워크 호출 0회: 이미 받은 hist에서 1개월/3개월 추세, 50/200일선 괴리, 거래량 배수, MFI 자금흐름 산출
    ret_1m = round(((price - closes_1y[-21]) / closes_1y[-21]) * 100.0, 2) if len(closes_1y) >= 21 and closes_1y[-21] > 0 else 0.0
    ret_3m = round(((price - closes_1y[-61]) / closes_1y[-61]) * 100.0, 2) if len(closes_1y) >= 61 and closes_1y[-61] > 0 else 0.0
    sma50_gap = round(((price - (sum(closes_1y[-50:]) / 50)) / (sum(closes_1y[-50:]) / 50)) * 100.0, 2) if len(closes_1y) >= 50 else None
    sma200_gap = round(((price - (sum(closes_1y[-200:]) / 200)) / (sum(closes_1y[-200:]) / 200)) * 100.0, 2) if len(closes_1y) >= 200 else None

    vol_ratio = None
    mfi_14 = None
    try:
        if "Volume" in hist.columns:
            vols = [float(v) for v in hist["Volume"].dropna().tail(25).tolist() if float(v) > 0]
            if len(vols) >= 20:
                v5 = sum(vols[-5:]) / 5.0
                v20 = sum(vols[-20:]) / 20.0
                if v20 > 0:
                    vol_ratio = round(v5 / v20, 2)
        if all(c in hist.columns for c in ("High", "Low", "Close", "Volume")):
            hdf = hist[["High", "Low", "Close", "Volume"]].dropna().tail(20)
            if len(hdf) >= 15:
                tp = (hdf["High"] + hdf["Low"] + hdf["Close"]) / 3.0
                mf = tp * hdf["Volume"]
                pos_mf, neg_mf = 0.0, 0.0
                tp_vals = tp.tolist()
                mf_vals = mf.tolist()
                for i in range(len(tp_vals) - 14, len(tp_vals)):
                    if tp_vals[i] > tp_vals[i - 1]:
                        pos_mf += float(mf_vals[i])
                    elif tp_vals[i] < tp_vals[i - 1]:
                        neg_mf += float(mf_vals[i])
                if pos_mf + neg_mf > 0:
                    mfi_14 = round(100.0 * pos_mf / (pos_mf + neg_mf), 1)
    except Exception:
        pass

    return {
        "ticker": ticker,
        "market": market,
        "name": meta.get("name") or ticker,
        "sector": meta.get("sector") or ("국내주식" if market == "KR" else "미국주식"),
        "price": round(price, 2 if market == "US" else 0),
        "prev_close": round(prev_close, 2 if market == "US" else 0),
        "day_pct": day_pct,
        "ret_1m": ret_1m,
        "ret_3m": ret_3m,
        "sma50_gap": sma50_gap,
        "sma200_gap": sma200_gap,
        "vol_ratio": vol_ratio,
        "mfi_14": mfi_14,
        "div_annual": annual_div,
        "div_yield": round((annual_div / price) * 100.0, 2) if price > 0 else 0.0,
        "div_months": div_months,
        "div_schedule": div_schedule,
        "div_freq": infer_div_freq(div_months) if div_months else meta.get("divFreq", "무배당"),
        "ex_dates": ex_dates,
        **({"ex_next": ex_next} if ex_next else {}),
        "low_52": round(min(closes_1y), 2 if market == "US" else 0),
        "high_52": round(max(closes_1y), 2 if market == "US" else 0),
        "rsi": calc_rsi(closes_1y, 14),
        "vol_20": calc_ann_vol(closes_1y, 20),
        "isa_eligible": bool(meta.get("isaEligible", market == "KR")),
        "leverage": int(meta.get("leverage", 1)),
        "nasdaq_exposure": bool(meta.get("nasdaqExposure", False)),
        "source": source,
        "as_of": str(hist.index[-1].date()),
    }, ""


def fetch_next_ex_date(symbol: str) -> dict[str, str] | None:
    """Yahoo 일정(calendar)에 다음 배당락일이 '확정'으로 올라와 있으면 반환. 없거나 지난 날짜면 None."""
    try:
        import yfinance as yf

        cal = yf.Ticker(symbol).calendar
        if not isinstance(cal, dict):
            return None
        ex = cal.get("Ex-Dividend Date")
        pay = cal.get("Dividend Date")
        if ex is None:
            return None
        ex_s = str(ex)[:10]
        today = datetime.now(KST).date().isoformat()
        if ex_s < today:
            return None
        out = {"date": ex_s}
        if pay is not None:
            out["pay"] = str(pay)[:10]
        return out
    except Exception:
        return None


def monthly_series_from_daily(hist: Any) -> dict[str, Any] | None:
    """일봉(분할 반영 종가 + 배당락일 배당금) -> 완결된 월별 [주가 수익률], [배당 수익률].

    - 주가 수익률 p_t = 월말 종가_t / 월말 종가_(t-1) - 1  (배당 제외)
    - 배당 수익률 d_t = 그 달 배당락 배당금 합 / 월말 종가_(t-1)
    - 아직 끝나지 않은 이번 달은 제외
    """
    if hist is None or hist.empty or "Close" not in hist.columns:
        return None
    close = hist["Close"].dropna()
    close = close[close > 0]
    if len(close) < 40:
        return None
    divs = hist["Dividends"] if "Dividends" in hist.columns else None

    month_close: dict[str, float] = {}
    for ts, v in close.items():
        month_close[f"{ts.year:04d}-{ts.month:02d}"] = float(v)  # 같은 달이면 마지막 값(월말)으로 덮어씀
    month_div: dict[str, float] = {}
    if divs is not None:
        for ts, v in divs.items():
            fv = float(v)
            if fv > 0 and not math.isnan(fv):
                k = f"{ts.year:04d}-{ts.month:02d}"
                month_div[k] = month_div.get(k, 0.0) + fv

    months = sorted(month_close.keys())
    last_ts = close.index[-1]
    now = datetime.now(KST)
    cur_key = f"{now.year:04d}-{now.month:02d}"
    # 마지막 달이 아직 진행 중(이번 달)이거나 월말 거래일 전이면 버림
    if months and (months[-1] == cur_key or last_ts.day < 25):
        months = months[:-1]
    if len(months) < 4:
        return None

    # 연속 달력 월(ym_start..ym_end)로 정렬해 거래정지 등으로 빈 달이 있어도 인덱스가 밀리지 않게 보정
    y0, m0 = map(int, months[0].split("-"))
    y1, m1 = map(int, months[-1].split("-"))
    start_idx, end_idx = y0 * 12 + (m0 - 1), y1 * 12 + (m1 - 1)
    cal_months = [f"{i // 12:04d}-{(i % 12) + 1:02d}" for i in range(start_idx, end_idx + 1)]
    if len(cal_months) < 4:
        return None

    p: list[float] = []
    d: list[float] = []
    prev_c = month_close[cal_months[0]]
    for ym in cal_months[1:]:
        cur_c = month_close.get(ym)
        if cur_c is None or prev_c <= 0:
            p.append(0.0)
            d.append(0.0)
            continue
        pr = cur_c / prev_c - 1.0
        dr = month_div.get(ym, 0.0) / prev_c
        if math.isnan(pr) or abs(pr) > 3:  # 데이터 오류 방어
            pr = 0.0
        if math.isnan(dr) or dr < 0 or dr > 0.5:
            dr = 0.0
        p.append(round(pr, 5))
        d.append(round(dr, 5))
        prev_c = cur_c
    return {"s": cal_months[1], "e": cal_months[-1], "p": p, "d": d}


def fetch_longterm_one(ticker: str, market: str, meta: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    yf_symbol = meta.get("yf") or (f"{ticker}.KS" if market == "KR" else ticker)
    symbols = [yf_symbol]
    if market == "KR" and yf_symbol.endswith(".KS"):
        symbols.append(f"{ticker}.KQ")
    if ticker == "SPYM":
        symbols.append("SPLG")
    hist, used_or_reason = fetch_history_with_retry(symbols, period="10y", actions=True, attempts=2)
    if hist is None:
        return None, used_or_reason
    series = monthly_series_from_daily(hist)
    if not series:
        return None, "월간 데이터 부족(상장 4개월 미만)"
    series["m"] = market
    series["src"] = used_or_reason
    return series, ""


def collect_longterm(targets: list[tuple[str, str]], catalog: dict[str, dict[str, Any]], force: bool = False) -> None:
    """미래 자산 시뮬레이터용 10년 월간 수익률. 최근 6일 안에 만든 파일이 있으면 새 종목만 받는다."""
    started = time.monotonic()
    prev: dict[str, Any] = {}
    try:
        if LONGTERM_PATH.exists():
            prev = load_json(LONGTERM_PATH) or {}
    except Exception as exc:
        print(f"[WARN] longterm.json unreadable: {exc}")
    prev_t: dict[str, Any] = prev.get("tickers") or {}

    want: list[tuple[str, str]] = list(targets)
    seen = {tk for tk, _ in want}
    for tk in LONGTERM_EXTRA:
        if tk not in seen:
            want.append((tk, "US"))
            seen.add(tk)

    fresh = False
    try:
        upd = datetime.strptime(str(prev.get("updated", ""))[:10], "%Y-%m-%d").replace(tzinfo=KST)
        fresh = (datetime.now(KST) - upd).days < LONGTERM_MAX_AGE_DAYS
    except Exception:
        fresh = False
    prev_missing: dict[str, str] = prev.get("missing") or {}
    # 이번 주에 이미 실패한 종목(상장 직후 등)은 다음 주 갱신 때 다시 시도
    todo = [(tk, m) for tk, m in want if force or not fresh or (tk not in prev_t and tk not in prev_missing)]
    if not todo:
        print(f"[LONGTERM] up to date ({prev.get('updated')}, {len(prev_t)} tickers) - skip")
        return

    out: dict[str, Any] = {tk: prev_t[tk] for tk, _ in want if tk in prev_t}
    ok_n = 0
    missing: dict[str, str] = dict(prev_missing) if (fresh and not force) else {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(fetch_longterm_one, tk, m, catalog.get(tk, {"market": m})): tk for tk, m in todo}
        for fut in as_completed(futs):
            tk = futs[fut]
            try:
                series, reason = fut.result()
            except Exception as exc:
                series, reason = None, _err_text(exc)
            if series:
                out[tk] = series
                ok_n += 1
            else:
                print(f"[LONGTERM-SKIP] {tk}: {reason[:160]}" + (" (직전 값 유지)" if tk in out else ""))
                if tk not in out:
                    missing[tk] = datetime.now(KST).strftime("%Y-%m-%d")

    ordered = {tk: out[tk] for tk, _ in want if tk in out}
    payload = {
        "schema": 1,
        "updated": prev.get("updated") if (fresh and not force) else datetime.now(KST).strftime("%Y-%m-%d"),
        "note": "p=월간 주가 수익률(배당 제외), d=월간 배당 수익률, s/e=첫/마지막 월",
        "tickers": ordered,
        "missing": {tk: missing[tk] for tk in missing if tk in seen and tk not in ordered},
    }
    if ok_n == 0 and prev_t and payload["missing"] == (prev.get("missing") or {}):
        print("[LONGTERM] nothing fetched - keep previous file")
        return
    LONGTERM_PATH.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[LONGTERM] wrote {len(ordered)} tickers ({ok_n} refreshed) in {time.monotonic() - started:.1f}s")


def compute_qqq_sma200(hist: Any) -> dict[str, Any] | None:
    """QQQ 일봉(이미 받아둔 history)으로 200일선 ±2% 신호 계산."""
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
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=10)
    except Exception as exc:
        print(f"[WARN] Telegram notify failed: {exc}")


def _fetch_fred_latest(series_id: str, timeout: float = 2.5) -> dict[str, Any] | None:
    """FRED 공개 CSV에서 최신 유효 관측치 1건 조회 (API 키 불필요 · 0원 · 짧은 타임아웃으로 수집 지연 방지)."""
    try:
        r = requests.get(
            f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        if not r.ok:
            return None
        for line in reversed(r.text.strip().splitlines()):
            parts = line.split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                try:
                    val = float(parts[1])
                    return {"value": round(val, 2), "as_of": parts[0].strip()}
                except ValueError:
                    continue
    except Exception:
        pass
    return None


def _fetch_bis_policy_rate(country: str) -> dict[str, Any] | None:
    """BIS(국제결제은행) 공식 중앙은행 기준금리 일간 CSV (US/KR 공통 · API 키 불필요 · 0원)."""
    try:
        r = requests.get(
            f"https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/D.{country}?lastNObservations=3&format=csv",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=8,
        )
        if r.ok:
            lines = [ln for ln in r.text.strip().splitlines() if ln]
            if len(lines) >= 2:
                headers = [h.strip() for h in lines[0].split(",")]
                if "TIME_PERIOD" in headers and "OBS_VALUE" in headers:
                    t_idx = headers.index("TIME_PERIOD")
                    v_idx = headers.index("OBS_VALUE")
                    import csv
                    for row in reversed(list(csv.reader(lines[1:]))):
                        if len(row) > max(t_idx, v_idx) and row[v_idx]:
                            return {"value": round(float(row[v_idx]), 3), "as_of": row[t_idx].strip(), "source": f"BIS({country})"}
    except Exception:
        pass
    return None


def _fetch_us_fed_rate() -> dict[str, Any] | None:
    """미국 연준 기준금리: 1) 뉴욕연준 공식 EFFR JSON -> 2) BIS 공식 D.US -> 3) FRED 폴백."""
    try:
        r = requests.get(
            "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json",
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=8,
        )
        if r.ok:
            rows = (r.json() or {}).get("refRates") or []
            if rows:
                row = rows[0]
                lo = float(row.get("targetRateFrom") or 0)
                hi = float(row.get("targetRateTo") or 0)
                effr = float(row.get("percentRate") or 0)
                if hi > 0:
                    return {
                        "low": round(lo, 2),
                        "high": round(hi, 2),
                        "effr": round(effr, 2) if effr > 0 else round((lo + hi) / 2, 2),
                        "as_of": str(row.get("effectiveDate") or ""),
                        "source": "미 연준(NY Fed)",
                    }
    except Exception:
        pass

    bis = _fetch_bis_policy_rate("US")
    if bis and bis.get("value"):
        mid = float(bis["value"])
        return {
            "low": round(mid - 0.125, 2),
            "high": round(mid + 0.125, 2),
            "effr": round(mid, 2),
            "as_of": bis.get("as_of", ""),
            "source": "미 연준(BIS)",
        }

    lo = _fetch_fred_latest("DFEDTARL")
    hi = _fetch_fred_latest("DFEDTARU")
    if lo and hi:
        return {
            "low": lo["value"],
            "high": hi["value"],
            "effr": round((lo["value"] + hi["value"]) / 2, 2),
            "as_of": hi.get("as_of", ""),
            "source": "미 연준(FRED)",
        }
    return None


def _fetch_kr_base_rate() -> dict[str, Any] | None:
    """BIS(국제결제은행) 공식 한국은행 기준금리 일간 CSV (API 키 불필요 · 0원)."""
    bis = _fetch_bis_policy_rate("KR")
    if bis:
        return {"value": round(float(bis["value"]), 2), "as_of": bis["as_of"], "source": "한국은행(BIS)"}
    fb = _fetch_fred_latest("IRSTCI01KRM156N")
    if fb:
        fb["source"] = "FRED(한국 단기금리)"
        return fb
    return None


def _fetch_macro_yf(symbol: str, decimals: int = 2, period: str = "2mo", keep_series: bool = False) -> dict[str, Any] | None:
    hist, _ = fetch_history_with_retry([symbol], period=period, actions=False, attempts=2)
    if hist is None:
        return None
    s_close = hist["Close"].dropna()
    closes = [float(x) for x in s_close.tolist()]
    if not closes:
        return None
    val = closes[-1]
    prev = closes[-2] if len(closes) >= 2 else val
    day_pct = round(((val - prev) / prev) * 100.0, 2) if prev > 0 else 0.0
    ref_m1 = closes[-21] if len(closes) >= 21 else closes[0]
    m1_pct = round(((val - ref_m1) / ref_m1) * 100.0, 2) if ref_m1 > 0 else 0.0
    res: dict[str, Any] = {
        "value": round(val, decimals),
        "prev": round(prev, decimals),
        "day_pct": day_pct,
        "m1_pct": m1_pct,
        "as_of": str(s_close.index[-1].date()),
    }
    if keep_series:
        res["_series"] = [[str(idx.date()), round(float(v), decimals)] for idx, v in s_close.tail(260).items()]
    return res


def _fetch_fear_greed() -> dict[str, Any] | None:
    """CNN 공포·탐욕 지수 공식 JSON (0원 · 무인증)."""
    try:
        r = requests.get(
            "https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Accept": "application/json",
                "Referer": "https://edition.cnn.com/markets/fear-and-greed",
            },
            timeout=8,
        )
        if r.ok:
            fg = (r.json() or {}).get("fear_and_greed") or {}
            score = float(fg.get("score"))
            if 0 <= score <= 100:
                return {
                    "score": round(score, 1),
                    "rating": str(fg.get("rating") or ""),
                    "prev_close": round(float(fg.get("previous_close") or score), 1),
                    "prev_1w": round(float(fg.get("previous_1_week") or score), 1),
                    "prev_1m": round(float(fg.get("previous_1_month") or score), 1),
                    "as_of": str(fg.get("timestamp") or "")[:10],
                    "source": "CNN Fear & Greed",
                }
    except Exception:
        pass
    return None


def _synthetic_fear_greed(vix: dict[str, Any] | None, sp500: dict[str, Any] | None) -> dict[str, Any] | None:
    if not vix:
        return None
    v = float(vix.get("value", 20))
    m1 = float(sp500.get("m1_pct", 0)) if sp500 else 0.0
    # VIX 12 -> 80, VIX 20 -> 50, VIX 32 -> 15 수준 + S&P 1개월 모멘텀 보정
    vix_score = max(5.0, min(95.0, 100.0 - (v - 10.0) * 3.2))
    mom_score = max(10.0, min(90.0, 50.0 + m1 * 4.5))
    score = round(vix_score * 0.65 + mom_score * 0.35, 1)
    rating = "extreme fear" if score < 25 else ("fear" if score < 45 else ("neutral" if score <= 55 else ("greed" if score <= 75 else "extreme greed")))
    return {
        "score": score,
        "rating": rating,
        "prev_close": score,
        "prev_1w": score,
        "prev_1m": score,
        "as_of": vix.get("as_of", ""),
        "source": "VIX·모멘텀 자체산출",
    }


def collect_macro(prev_macro: dict[str, Any]) -> dict[str, Any]:
    """주요 주가지수 · 반도체 · 금리(한/미) · 원자재(금/유가/구리) · 환율(DXY) · BTC · VIX · 공포탐욕 병렬 수집."""
    yf_specs = {
        "sp500": ("^GSPC", 2),
        "nasdaq": ("^IXIC", 2),
        "kospi": ("^KS11", 2),
        "kosdaq": ("^KQ11", 2),
        "sox": ("^SOX", 1),
        "vix": ("^VIX", 2),
        "gold": ("GC=F", 1),
        "wti": ("CL=F", 2),
        "copper": ("HG=F", 2),
        "btc": ("BTC-USD", 0),
        "dxy": ("DX-Y.NYB", 2),
        "us10y": ("^TNX", 2),
        "us2y": ("2YY=F", 2),
    }
    with ThreadPoolExecutor(max_workers=10) as mpool:
        yf_futs = {
            k: mpool.submit(_fetch_macro_yf, sym, dec, "1y" if k in ("sp500", "nasdaq") else "2mo", k in ("sp500", "nasdaq"))
            for k, (sym, dec) in yf_specs.items()
        }
        us_fed_fut = mpool.submit(_fetch_us_fed_rate)
        kr_base_fut = mpool.submit(_fetch_kr_base_rate)
        kr10y_fut = mpool.submit(_fetch_fred_latest, "IRLTLT01KRM156N")
        fg_fut = mpool.submit(_fetch_fear_greed)

        out: dict[str, Any] = {}
        for k, fut in yf_futs.items():
            val = None
            try:
                val = fut.result()
            except Exception:
                pass
            if val:
                out[k] = val
            elif prev_macro.get(k):
                kept = dict(prev_macro[k])
                kept["stale"] = True
                out[k] = kept

        rates: dict[str, Any] = {}
        prev_rates = prev_macro.get("rates") or {}

        us_fed = None
        try:
            us_fed = us_fed_fut.result()
        except Exception:
            pass
        if us_fed:
            rates["us_fed_low"] = {"value": us_fed["low"], "as_of": us_fed["as_of"], "source": us_fed["source"]}
            rates["us_fed_high"] = {"value": us_fed["high"], "as_of": us_fed["as_of"], "source": us_fed["source"]}
            rates["us_effr"] = us_fed["effr"]
        elif prev_rates.get("us_fed_low") and prev_rates.get("us_fed_high"):
            rates["us_fed_low"] = dict(prev_rates["us_fed_low"])
            rates["us_fed_high"] = dict(prev_rates["us_fed_high"])

        kr_base = None
        try:
            kr_base = kr_base_fut.result()
        except Exception:
            pass
        if kr_base:
            rates["kr_base"] = kr_base
        elif prev_rates.get("kr_base"):
            rates["kr_base"] = dict(prev_rates["kr_base"])

        kr10y = None
        try:
            kr10y = kr10y_fut.result()
        except Exception:
            pass
        if kr10y:
            rates["kr10y"] = kr10y
        elif prev_rates.get("kr10y"):
            rates["kr10y"] = dict(prev_rates["kr10y"])

        fg = None
        try:
            fg = fg_fut.result()
        except Exception:
            pass

    if out.get("us10y"):
        rates["us10y"] = {"value": out["us10y"]["value"], "day_pct": out["us10y"].get("day_pct", 0), "as_of": out["us10y"].get("as_of", "")}
    if out.get("us2y"):
        rates["us2y"] = {"value": out["us2y"]["value"], "day_pct": out["us2y"].get("day_pct", 0), "as_of": out["us2y"].get("as_of", "")}
    elif prev_rates.get("us2y"):
        rates["us2y"] = dict(prev_rates["us2y"])

    if rates.get("us10y") and rates.get("us2y"):
        rates["us_spread_10_2"] = round(float(rates["us10y"]["value"]) - float(rates["us2y"]["value"]), 2)
    if rates.get("us_fed_high") and rates.get("kr_base"):
        rates["kr_us_spread"] = round(float(rates["kr_base"]["value"]) - float(rates["us_fed_high"]["value"]), 2)
    out["rates"] = rates

    if not fg:
        fg = _synthetic_fear_greed(out.get("vix"), out.get("sp500"))
    if fg:
        out["fear_greed"] = fg
    elif prev_macro.get("fear_greed"):
        kept = dict(prev_macro["fear_greed"])
        kept["stale"] = True
        out["fear_greed"] = kept

    print(
        f"[MACRO] S&P={out.get('sp500',{}).get('value')} SOX={out.get('sox',{}).get('value')} "
        f"VIX={out.get('vix',{}).get('value')} F&G={out.get('fear_greed',{}).get('score')} "
        f"FED={rates.get('us_fed_low',{}).get('value')}~{rates.get('us_fed_high',{}).get('value')} "
        f"US10Y={rates.get('us10y',{}).get('value')} KR={rates.get('kr_base',{}).get('value')}"
    )
    return out


def collect_live() -> dict[str, Any]:
    started = time.monotonic()
    catalog = build_catalog_lookup()
    tracked = load_json(TRACKED_PATH)

    targets: list[tuple[str, str]] = []
    seen = set()
    for tk in tracked.get("core_strategy", []):
        k = (tk.upper(), "US")
        if k[0] not in seen:
            seen.add(k[0])
            targets.append(k)
    for tk in tracked.get("kr", []):
        k = (tk.upper(), "KR")
        if k[0] not in seen:
            seen.add(k[0])
            targets.append(k)
    for tk in tracked.get("us", []):
        k = (tk.upper(), "US")
        if k[0] not in seen:
            seen.add(k[0])
            targets.append(k)

    prev = load_previous_output()
    prev_quotes: dict[str, Any] = prev.get("quotes") or {}
    prev_as_of_fallback = str(prev.get("updated_kst", ""))[:10]

    quotes: dict[str, dict[str, Any]] = {}
    failed: list[dict[str, Any]] = []
    macro: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        kis_future = pool.submit(get_kis_token)

        # 1) QQQ를 먼저 1회 받아 yfinance 세션(쿠키·캐시)을 초기화 -> 동시 시작 시 첫 종목 실패 방지.
        #    같은 데이터로 200일선과 QQQ 시세를 함께 계산(중복 다운로드 제거).
        qqq_hist, qqq_reason = fetch_history_with_retry(["QQQ"], period="2y")
        sma200: dict[str, Any] | None = None
        if qqq_hist is not None:
            try:
                sma200 = compute_qqq_sma200(qqq_hist)
            except Exception as exc:
                print(f"[WARN] SMA200 calc failed: {_err_text(exc)}")
        else:
            print(f"[WARN] QQQ history failed: {qqq_reason}")

        # 2) 환율 + 전 종목 시세·배당 + 거시 시장 지표 병렬 수집
        fx_future = pool.submit(fetch_usd_krw, prev.get("fx"))
        kis_token = kis_future.result()
        quote_futures = {}
        for tk, market in targets:
            meta = catalog.get(tk, {"market": market, "name": tk})
            pre = qqq_hist if (tk == "QQQ" and qqq_hist is not None) else None
            quote_futures[pool.submit(fetch_quote_yf, tk, market, meta, kis_token, pre)] = (tk, market)

        macro_fut = pool.submit(collect_macro, prev.get("macro") or {})

        for fut in as_completed(quote_futures):
            tk, market = quote_futures[fut]
            try:
                q, reason = fut.result()
            except Exception as exc:
                q, reason = None, _err_text(exc)
            if q:
                quotes[tk] = q
                print(f"[OK] {tk} ({market}): {q['price']} | div={q['div_annual']}")
                continue
            prev_q = prev_quotes.get(tk)
            if prev_q:
                kept = dict(prev_q)
                kept["stale"] = True
                kept["stale_reason"] = reason[:180]
                kept.setdefault("as_of", prev_as_of_fallback)
                quotes[tk] = kept
                print(f"[KEEP] {tk} ({market}): 수집 실패 -> 직전 값 유지 (as_of {kept.get('as_of')}) | {reason}")
            else:
                print(f"[FAIL] {tk} ({market}): {reason}")
            failed.append({"ticker": tk, "market": market, "reason": reason[:180], "kept_previous": bool(prev_q)})

        fx = fx_future.result()
        try:
            macro = macro_fut.result()
        except Exception as exc:
            print(f"[WARN] macro collect failed: {_err_text(exc)}")
            macro = prev.get("macro") or {}

    if sma200 is None and prev.get("sma200_signal"):
        sma200 = dict(prev["sma200_signal"])
        sma200["stale"] = True
        print(f"[KEEP] QQQ SMA200: 계산 실패 -> 직전 값 유지 (as_of {sma200.get('as_of')})")

    # 추적 목록 순서로 정렬 (커밋 diff를 작게 유지)
    ordered = {tk: quotes[tk] for tk, _ in targets if tk in quotes}

    if failed:
        names = ", ".join(f["ticker"] for f in failed)
        print(f"::warning title=시세 수집 일부 실패::{names} (직전 값 유지 여부는 로그 [KEEP]/[FAIL] 참고)")

    # 벤치마크 일봉 시리즈 분리 (macro 객체 비대화 방지 + 이전 값 폴백)
    prev_bench = prev.get("benchmarks") or {}
    benchmarks: dict[str, Any] = {}
    for bk in ("sp500", "nasdaq"):
        item = macro.get(bk)
        if isinstance(item, dict) and item.get("_series"):
            benchmarks[bk] = item.pop("_series")
        elif prev_bench.get(bk):
            benchmarks[bk] = prev_bench[bk]

    data_out = {
        "schema_version": 4,
        "mode": "live",
        "updated_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "fx": {"usd_krw": fx["rate"], "source": fx["source"], "date": fx["date"]},
        "quotes": ordered,
        "macro": macro,
        "benchmarks": benchmarks,
        "failed": failed,
        "collect_sec": round(time.monotonic() - started, 1),
        "sma200_signal": sma200,
    }
    data_out["_targets"] = targets
    data_out["_catalog"] = catalog
    return data_out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Syntax/catalog check only")
    parser.add_argument("--longterm", action="store_true", help="Force refresh longterm.json")
    args = parser.parse_args()
    if args.check:
        cat = build_catalog_lookup()
        print(f"[CHECK OK] catalog entries={len(cat)}")
        return

    data = collect_live()
    targets = data.pop("_targets", [])
    catalog = data.pop("_catalog", {})
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    stale_n = sum(1 for q in data.get("quotes", {}).values() if q.get("stale"))
    print(
        f"[DONE] Wrote {OUTPUT_PATH} ({len(data.get('quotes', {}))} tickers, stale={stale_n}, "
        f"fx={data['fx']['usd_krw']} [{data['fx']['source']}], {data.get('collect_sec')}s)"
    )
    send_telegram_signal(data)
    try:
        collect_longterm(targets, catalog, force=args.longterm or os.getenv("LONGTERM_FORCE") == "1")
    except Exception as exc:  # 시뮬레이터 데이터 실패가 시세 수집을 망치지 않도록
        print(f"[WARN] longterm collect failed: {_err_text(exc)}")


if __name__ == "__main__":
    main()
