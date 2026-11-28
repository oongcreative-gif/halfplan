"""
거래대금 + 강양봉 스캐너
조건: 거래대금 >= 2000억, 몸통(시가→종가) 상승률 >= +8%
결과: data/hits.json (포착 목록), data/charts/<코드>.json (차트용 일봉)

사용법
  python scan.py                      # 오늘(장 마감 후) 스캔
  python scan.py --date 20261127      # 특정일 스캔
  python scan.py --backfill-from 20260801   # 그날부터 오늘까지 전부 스캔
  (GitHub Actions에서는 환경변수 SCAN_DATE / BACKFILL_FROM 으로도 받음)
"""
import argparse
import datetime as dt
import json
import os
import re
import time
from pathlib import Path

import pandas as pd
import requests

# ───────── 조건 (여기 숫자만 바꾸면 됨) ─────────
MIN_AMOUNT = int(float(os.getenv("MIN_AMOUNT", 2000)) * 1e8)   # 거래대금 하한 (억 단위 입력)
MIN_CHANGE = float(os.getenv("MIN_CHANGE", 8.0))               # 몸통(시가→종가) 상승률 하한 (%)
CHART_BARS_BEFORE = 120   # 포착일 이전에 보여줄 봉 수
# ───────────────────────────────────────────────

ROOT = Path(__file__).parent
DATA = ROOT / "data"
CHARTS = DATA / "charts"
HITS_FILE = DATA / "hits.json"
SECTOR_FILE = DATA / "sectors.json"
KST = dt.timezone(dt.timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

COLS = ["code", "name", "market", "open", "high", "low", "close",
        "change_pct", "volume", "amount", "marcap"]


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ───────── 1. 하루치 전 종목 시세 ─────────
def snapshot_pykrx(day: dt.date) -> pd.DataFrame:
    from pykrx import stock
    ymd = day.strftime("%Y%m%d")
    frames = []
    for mkt in ("KOSPI", "KOSDAQ"):
        o = stock.get_market_ohlcv(ymd, market=mkt)
        if o is None or o.empty:
            continue
        c = stock.get_market_cap(ymd, market=mkt)
        df = o.join(c[["시가총액"]], how="left")
        df["market"] = mkt
        frames.append(df)
    if not frames:
        return pd.DataFrame(columns=COLS)
    df = pd.concat(frames)
    df = df.rename(columns={"시가": "open", "고가": "high", "저가": "low", "종가": "close",
                            "거래량": "volume", "거래대금": "amount", "등락률": "change_pct",
                            "시가총액": "marcap"})
    df["code"] = df.index.astype(str).str.zfill(6)
    df = df[df["volume"] > 0]                      # 휴장일이면 전부 0 → 빈 표
    if df.empty:
        return pd.DataFrame(columns=COLS)
    df["name"] = ""                                # 이름은 포착 종목만 나중에 채움
    return df[COLS].reset_index(drop=True)


def snapshot_fdr_today() -> pd.DataFrame:
    """pykrx가 막혔을 때 오늘 시세만 FinanceDataReader로 대체"""
    import FinanceDataReader as fdr
    df = fdr.StockListing("KRX")
    df = df[df["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])].copy()
    df = df.rename(columns={"Code": "code", "Name": "name", "Market": "market", "Open": "open",
                            "High": "high", "Low": "low", "Close": "close", "Volume": "volume",
                            "ChagesRatio": "change_pct", "Amount": "amount", "Marcap": "marcap"})
    df["market"] = df["market"].replace({"KOSDAQ GLOBAL": "KOSDAQ"})
    df = df[df["volume"] > 0]
    return df[COLS].reset_index(drop=True)


def get_snapshot(day: dt.date, is_today: bool) -> pd.DataFrame:
    try:
        df = snapshot_pykrx(day)
        if not df.empty and df["amount"].sum() > 0:
            return df
    except Exception as e:
        print(f"  pykrx 실패: {e}")
    if is_today:
        try:
            print("  FinanceDataReader로 대체 시도")
            return snapshot_fdr_today()
        except Exception as e:
            print(f"  FDR 실패: {e}")
    return pd.DataFrame(columns=COLS)


# ───────── 2. 조건 필터 ─────────
def find_hits(df: pd.DataFrame) -> pd.DataFrame:
    for col in ["open", "close", "change_pct", "amount", "marcap"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[df["open"] > 0].copy()
    df["body_pct"] = (df["close"] / df["open"] - 1) * 100       # 몸통: 시가 → 종가 상승률
    m = (df["amount"] >= MIN_AMOUNT) & (df["body_pct"] >= MIN_CHANGE)
    return df[m].copy()


# ───────── 3. 종목명 / 섹터 ─────────
def fill_name(code: str) -> str:
    try:
        from pykrx import stock
        n = stock.get_market_ticker_name(code)
        if isinstance(n, str) and n:
            return n
    except Exception:
        pass
    try:
        r = requests.get(f"https://finance.naver.com/item/main.naver?code={code}", headers=UA, timeout=10)
        r.encoding = "euc-kr"
        m = re.search(r"<title>\s*([^:<]+?)\s*:", r.text)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return code


_krx_desc = None


def get_sector(code: str, cache: dict) -> str:
    if cache.get(code):
        return cache[code]
    sector = ""
    # (1) 네이버 업종
    try:
        r = requests.get(f"https://finance.naver.com/item/main.naver?code={code}", headers=UA, timeout=10)
        r.encoding = "euc-kr"
        m = re.search(r"type=upjong&(?:amp;)?no=\d+\"[^>]*>([^<]+)</a>", r.text)
        if m:
            sector = m.group(1).strip()
    except Exception:
        pass
    # (2) 안 되면 KRX 업종 분류
    if not sector:
        global _krx_desc
        try:
            if _krx_desc is None:
                import FinanceDataReader as fdr
                _krx_desc = fdr.StockListing("KRX-DESC").set_index("Code")
            sector = str(_krx_desc.loc[code].get("Industry") or _krx_desc.loc[code].get("Sector") or "")
        except Exception:
            pass
    cache[code] = sector or "미분류"
    time.sleep(0.2)
    return cache[code]


# ───────── 4. 차트 데이터 ─────────
def fetch_daily(code: str, start: dt.date, end: dt.date) -> pd.DataFrame:
    try:
        import FinanceDataReader as fdr
        df = fdr.DataReader(code, start.isoformat(), end.isoformat())
        if df is not None and not df.empty:
            return df[["Open", "High", "Low", "Close", "Volume"]]
    except Exception as e:
        print(f"  FDR 일봉 실패 {code}: {e}")
    try:
        from pykrx import stock
        df = stock.get_market_ohlcv(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"), code)
        df = df.rename(columns={"시가": "Open", "고가": "High", "저가": "Low", "종가": "Close", "거래량": "Volume"})
        return df[["Open", "High", "Low", "Close", "Volume"]]
    except Exception as e:
        print(f"  pykrx 일봉 실패 {code}: {e}")
    return pd.DataFrame()


def update_chart(code: str, first_hit: dt.date, today: dt.date):
    start = first_hit - dt.timedelta(days=int(CHART_BARS_BEFORE * 1.6) + 10)
    df = fetch_daily(code, start, today)
    if df.empty:
        return False
    df = df[df["Volume"] > 0]
    bars = [{"t": idx.strftime("%Y-%m-%d"), "o": float(r.Open), "h": float(r.High),
             "l": float(r.Low), "c": float(r.Close), "v": int(r.Volume)}
            for idx, r in df.iterrows()]
    save_json(CHARTS / f"{code}.json", bars)
    return True


# ───────── 5. 텔레그램 (선택) ─────────
def telegram(new_hits):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat or not new_hits:
        return
    lines = [f"🔥 거래대금 {MIN_AMOUNT // 100_000_000:,}억↑ · 몸통 +{MIN_CHANGE:g}%↑ 양봉 {len(new_hits)}종목"]
    for h in new_hits:
        lines.append(f"• {h['name']} 몸통 +{h['body_pct']:.1f}% (전일비 {h['change_pct']:+.1f}%) | {h['amount'] / 1e8:,.0f}억 | "
                     f"시총 {fmt_cap(h['marcap'])} | {h['sector']}")
    site = os.getenv("SITE_URL")
    if site:
        lines.append(site)
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": "\n".join(lines)}, timeout=10)
    except Exception as e:
        print(f"텔레그램 실패: {e}")


def fmt_cap(v):
    v = float(v or 0)
    return f"{v / 1e12:.1f}조" if v >= 1e12 else f"{v / 1e8:,.0f}억"


# ───────── 메인 ─────────
def business_days(start: dt.date, end: dt.date):
    d = start
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += dt.timedelta(days=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=os.getenv("SCAN_DATE") or "")
    ap.add_argument("--backfill-from", default=os.getenv("BACKFILL_FROM") or "")
    args = ap.parse_args()

    today = dt.datetime.now(KST).date()
    parse = lambda s: dt.datetime.strptime(s.replace("-", ""), "%Y%m%d").date()
    if args.backfill_from:
        days = list(business_days(parse(args.backfill_from), today))
    elif args.date:
        days = [parse(args.date)]
    else:
        days = [today]
    backfill = len(days) > 1

    hits = load_json(HITS_FILE, [])
    seen = {(h["date"], h["code"]) for h in hits}
    sectors = load_json(SECTOR_FILE, {})
    new_hits = []

    for day in days:
        print(f"[{day}] 스캔")
        snap = get_snapshot(day, is_today=(day == today))
        if snap.empty:
            print("  휴장 또는 데이터 없음")
            continue
        found = find_hits(snap)
        print(f"  전체 {len(snap)}종목 중 {len(found)}종목 포착")
        for _, r in found.iterrows():
            key = (day.isoformat(), r["code"])
            if key in seen:
                continue
            h = {
                "date": day.isoformat(),
                "code": r["code"],
                "name": r["name"] or fill_name(r["code"]),
                "market": r["market"],
                "open": float(r["open"]),
                "close": float(r["close"]),
                "change_pct": round(float(r["change_pct"]), 2),
                "body_pct": round(float(r["body_pct"]), 2),
                "amount": int(r["amount"]),
                "marcap": int(r["marcap"] or 0),
                "sector": get_sector(r["code"], sectors),
            }
            hits.append(h)
            new_hits.append(h)
            seen.add(key)
            print(f"   + {h['name']} 몸통 +{h['body_pct']}% {h['amount'] / 1e8:,.0f}억")
        if backfill:
            time.sleep(0.5)

    hits.sort(key=lambda h: (h["date"], h["amount"]), reverse=True)
    save_json(HITS_FILE, hits)
    save_json(SECTOR_FILE, sectors)

    # 차트 갱신: 새로 포착된 종목 + 최근 60일 안에 포착된 종목(포착 이후 흐름 보이게)
    recent = today - dt.timedelta(days=60)
    first_hit = {}
    for h in hits:
        d = dt.date.fromisoformat(h["date"])
        first_hit[h["code"]] = min(first_hit.get(h["code"], d), d)
    targets = {h["code"] for h in new_hits} | {
        h["code"] for h in hits if dt.date.fromisoformat(h["date"]) >= recent}
    targets |= {c for c in first_hit if not (CHARTS / f"{c}.json").exists()}
    print(f"차트 갱신 {len(targets)}종목")
    for code in sorted(targets):
        update_chart(code, first_hit[code], today)
        time.sleep(0.2)

    save_json(DATA / "meta.json", {
        "updated": dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "min_amount_eok": MIN_AMOUNT // 100_000_000,
        "min_change": MIN_CHANGE,
    })

    if not backfill:
        telegram(new_hits)
    print(f"완료: 새로 {len(new_hits)}건, 누적 {len(hits)}건")


if __name__ == "__main__":
    main()
