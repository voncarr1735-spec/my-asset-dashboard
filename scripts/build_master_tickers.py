"""
한국(코스피·코스닥·국내상장 ETF 전체) + 미국(NASDAQ·NYSE·AMEX 전 종목/ETF)
자동완성 마스터 카탈로그(docs/tickers_master.json) 생성기.

- 공식 공개 소스만 사용:
  - 한국: FinanceDataReader (KRX 상장 종목 + 국내 ETF 전체)
  - 미국: NASDAQ Trader 공식 심볼 디렉토리 (nasdaqlisted.txt / otherlisted.txt)
- 오프라인/실패 시에도 docs/tickers.json 기본 카탈로그를 유지하여 워크플로가 중단되지 않음.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "docs"
SEED_PATH = DOCS_DIR / "tickers.json"
OUT_PATH = DOCS_DIR / "tickers_master.json"


def load_seed() -> list[list[Any]]:
    raw = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    rows: list[list[Any]] = []
    for market in ("kr", "us"):
        m = market.upper()
        for item in raw.get(market, []):
            # 경량 배열 포맷: [ticker, name, market, sector]
            rows.append([item["ticker"].upper(), item["name"], m, item.get("sector", "")])
    return rows


def fetch_kr_all() -> list[list[str]]:
    rows: list[list[str]] = []
    try:
        import FinanceDataReader as fdr

        for listing, label in (("KRX", "국내주식"), ("ETF/KR", "국내ETF")):
            try:
                df = fdr.StockListing(listing)
                code_col = "Code" if "Code" in df.columns else ("Symbol" if "Symbol" in df.columns else None)
                name_col = "Name" if "Name" in df.columns else None
                if not code_col or not name_col:
                    continue
                for _, r in df.iterrows():
                    code = str(r[code_col]).strip().zfill(6)
                    name = str(r[name_col]).strip()
                    if code and name:
                        rows.append([code, name, "KR", label])
            except Exception as exc:
                print(f"[WARN] KR {listing} listing failed: {exc}")
    except Exception as exc:
        print(f"[WARN] FinanceDataReader unavailable: {exc}")
    return rows


def fetch_us_all() -> list[list[str]]:
    rows: list[list[str]] = []
    urls = [
        ("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt", 0, 1, 6),
        ("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt", 0, 1, 4),
    ]
    for url, sym_idx, name_idx, etf_idx in urls:
        try:
            r = requests.get(url, timeout=20)
            if not r.ok:
                continue
            for line in r.text.splitlines()[1:]:
                if line.startswith("File Creation Time"):
                    break
                parts = line.split("|")
                if len(parts) <= max(sym_idx, name_idx, etf_idx):
                    continue
                sym = parts[sym_idx].strip().upper()
                name = parts[name_idx].strip()
                if not sym or "^" in sym or "$" in sym or "." in sym or len(sym) > 6:
                    continue
                # 긴 접미사 정리
                short_name = name.split(" - ")[0].strip()[:48]
                is_etf = parts[etf_idx].strip().upper() == "Y"
                rows.append([sym, short_name, "US", "미국ETF" if is_etf else "미국주식"])
        except Exception as exc:
            print(f"[WARN] US listing fetch failed ({url}): {exc}")
    return rows


def build_master(offline_only: bool = False) -> None:
    merged: dict[tuple[str, str], list[str]] = {}

    # 1. 큐레이션 시드 우선 (한글 병기·정확한 섹터 유지)
    for row in load_seed():
        merged[(row[2], row[0])] = row

    if not offline_only:
        for row in fetch_kr_all() + fetch_us_all():
            key = (row[2], row[0])
            if key not in merged:
                merged[key] = row

    items = list(merged.values())
    OUT_PATH.write_text(json.dumps({"count": len(items), "items": items}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[DONE] Wrote {OUT_PATH} ({len(items)} tickers)")


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("--offline", action="store_true")
    args = p.parse_args()
    build_master(offline_only=args.offline)
