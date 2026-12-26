"""
거래대금 + 강양봉 스캐너
조건: 거래대금 >= 2000억, 몸통(시가→종가) 상승률 >= +8%
KRX 로그인 필요 없음 (FinanceDataReader + 네이버)
결과: data/hits.json (포착 목록), data/charts/<코드>.json (차트용 일봉)

사용법
  python scan.py                      # 오늘(장 마감 후) 스캔
  python scan.py --date 20261127      # 특정일 스캔 (과거는 거래대금 추정치)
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


def _clean(o):
    """NaN/무한대는 브라우저가 못 읽어서 null 로 바꿔 저장"""
    if isinstance(o, float) and (o != o or o in (float("inf"), float("-inf"))):
        return None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    return o


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_clean(obj), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                    encoding="utf-8")


# ───────── 1. 시세 가져오기 (KRX 로그인 없이) ─────────
def listing_today() -> pd.DataFrame:
    """가장 최근 거래일 전 종목 시세 (FinanceDataReader, 로그인 불필요)"""
    import FinanceDataReader as fdr
    df = fdr.StockListing("KRX")
    df = df[df["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])].copy()
    df = df.rename(columns={"Code": "code", "Name": "name", "Market": "market", "Open": "open",
                            "High": "high", "Low": "low", "Close": "close", "Volume": "volume",
                            "ChagesRatio": "change_pct", "ChangesRatio": "change_pct", "Amount": "amount", "Marcap": "marcap"})
    df["market"] = df["market"].replace({"KOSDAQ GLOBAL": "KOSDAQ"})
    df["code"] = df["code"].astype(str).str.zfill(6)
    df = df[df["volume"] > 0]
    df["est"] = False
    return df[COLS + ["est"]].reset_index(drop=True)


def latest_trading_day() -> dt.date:
    """삼성전자 마지막 봉 날짜 = 가장 최근 거래일 (네이버)"""
    import FinanceDataReader as fdr
    start = (dt.datetime.now(KST) - dt.timedelta(days=14)).strftime("%Y-%m-%d")
    return fdr.DataReader("005930", start).index[-1].date()


def listing_is_final(day: dt.date) -> bool:
    """전 종목 시세 파일이 장 마감 후(16시 이후)에 갱신됐는지 확인. 장중 값이면 거래대금이 덜 쌓여 있음"""
    headers = {}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    try:
        r = requests.get("https://api.github.com/repos/FinanceData/fdr_krx_data_cache/commits",
                         params={"path": f"data/listing/krx/{day.isoformat()}.csv", "per_page": 1},
                         headers=headers, timeout=20)
        r.raise_for_status()
        commits = r.json()
        if not commits:
            return False
        t = dt.datetime.fromisoformat(commits[0]["commit"]["committer"]["date"].replace("Z", "+00:00"))
        return t.astimezone(KST) >= dt.datetime.combine(day, dt.time(16), KST)
    except Exception as e:
        print(f"  시세 갱신 시각 확인 실패: {e}")
        return False


def scan_history(start: dt.date, end: dt.date) -> pd.DataFrame:
    """과거 기간 스캔: 종목별 일봉(네이버)으로 계산. 네이버 일봉엔 거래대금이 없어서
    거래대금 = 거래량 x (시가+고가+저가+종가)/4 로 추정 → 사이트에 '추정' 표시"""
    import FinanceDataReader as fdr
    from concurrent.futures import ThreadPoolExecutor
    uni = listing_today()[["code", "name", "market", "close", "marcap"]]
    print(f"  대상 {len(uni)}종목, 종목별 일봉 조회 중…")
    fetch_from = (start - dt.timedelta(days=10)).isoformat()

    def one(row):
        try:
            d = fdr.DataReader(row.code, fetch_from, end.isoformat())
        except Exception:
            return []
        if d is None or d.empty:
            return []
        d = d[d["Volume"] > 0].copy()
        d["prev"] = d["Close"].shift(1)
        d["body"] = (d["Close"] / d["Open"] - 1) * 100
        d["amt"] = d["Volume"] * (d["Open"] + d["High"] + d["Low"] + d["Close"]) / 4
        d = d[(d.index.date >= start) & (d["body"] >= MIN_CHANGE) & (d["amt"] >= MIN_AMOUNT)]
        out = []
        for idx, r in d.iterrows():
            ratio = r.Close / row.close if row.close else 0   # 주식수 그대로라고 보고 그날 시총 환산
            out.append({"date": idx.date(), "code": row.code, "name": row.name, "market": row.market,
                        "open": r.Open, "high": r.High, "low": r.Low, "close": r.Close,
                        "change_pct": (r.Close / r.prev - 1) * 100 if r.prev else 0,
                        "volume": r.Volume, "amount": r.amt, "marcap": row.marcap * ratio, "est": True})
        return out

    rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for i, res in enumerate(ex.map(one, uni.itertuples(index=False)), 1):
            rows += res
            if i % 500 == 0:
                print(f"  {i}/{len(uni)}")
    return pd.DataFrame(rows)


# ───────── 2. 조건 필터 ─────────
def find_hits(df: pd.DataFrame) -> pd.DataFrame:
    for col in ["open", "close", "change_pct", "amount", "marcap"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[df["open"] > 0].copy()
    for col in ["open", "close", "amount"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["body_pct"] = (df["close"] / df["open"] - 1) * 100       # 몸통: 시가 → 종가 상승률
    m = (df["amount"] >= MIN_AMOUNT) & (df["body_pct"] >= MIN_CHANGE)
    return df[m].copy()


# ───────── 3. 종목명 / 섹터 ─────────
def fill_name(code: str) -> str:
    try:
        r = requests.get(f"https://finance.naver.com/item/main.naver?code={code}", headers=UA, timeout=10)
        r.encoding = "euc-kr"
        m = re.search(r"<title>\s*([^:<]+?)\s*:", r.text)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return code


# (찾을 단어들, 표시할 섹터) — 위에 있을수록 우선. 네이버 테마 이름에 단어가 들어 있으면 그 섹터로 분류
SECTOR_RULES = [
    (["반도체", "HBM"], "반도체"),
    (["2차전지", "전기차", "리튬", "배터리", "폐배터리"], "2차전지"),
    (["방위산업", "방산"], "방산"),
    (["원자력", "원전", "SMR"], "원전"),
    (["전력설비", "변압기", "전선", "스마트그리드", "전력저장", "ESS"], "전력설비"),
    (["조선"], "조선"),
    (["로봇"], "로봇"),
    (["우주항공", "인공위성", "누리호", "항공기부품", "드론", "UAM"], "우주항공"),
    (["보안"], "보안"),
    (["바이오", "제약", "신약", "의료", "진단", "치료", "항암", "백신", "mRNA", "비만", "줄기세포", "CMO"], "바이오"),
    (["인공지능", "AI", "챗봇", "클라우드", "데이터센터", "SI(시스템"], "AI·소프트웨어"),
    (["디스플레이", "OLED", "LED", "LCD"], "디스플레이"),
    (["카메라", "스마트폰", "폴더블", "갤럭시", "PCB", "MLCC", "통신", "5G"], "IT부품·통신"),
    (["태양광", "풍력", "수소", "신재생", "탄소"], "신재생에너지"),
    (["자동차", "자율주행", "타이어"], "자동차"),
    (["건설", "재건", "시멘트", "건자재", "GTX"], "건설"),
    (["증권", "은행", "보험", "금융", "지주사", "창투사"], "금융·지주"),
    (["게임"], "게임"),
    (["엔터", "미디어", "콘텐츠", "영화", "음악", "웹툰"], "엔터·미디어"),
    (["화장품", "미용"], "화장품"),
    (["음식료", "식품", "농업", "비료", "사료"], "음식료"),
    (["항공", "여행", "카지노", "면세", "골프", "테마파크"], "여행·레저"),
    (["철강", "비철", "구리", "희귀금속", "금속"], "철강·소재"),
    (["화학", "석유", "정유", "가스", "LPG"], "화학·에너지"),
    (["해운", "물류", "택배"], "해운·물류"),
    (["S7(삼성전자"], "반도체"),
    (["신규상장"], "신규상장"),
]

THEME_URL = os.getenv("THEME_URL", "https://raw.githubusercontent.com/oongcreative-gif/theme-scanner/main/data/th_themes.json")
THEME_FILE = DATA / "themes_cache.json"
BAD_SECTOR = {"", "nan", "None", "미분류"}
_theme_idx = None
_krx_desc = None


def _txt(v):
    return "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()


def theme_index() -> dict:
    """{종목코드: [네이버 테마, ...]} — 테마 스캐너가 모아둔 데이터 사용 (실패하면 저장본)"""
    global _theme_idx
    if _theme_idx is not None:
        return _theme_idx
    themes = {}
    try:
        r = requests.get(THEME_URL, timeout=20)
        r.raise_for_status()
        themes = r.json().get("themes", {})
        if len(themes) > 30:
            save_json(THEME_FILE, themes)
    except Exception as e:
        print(f"  테마 데이터 받기 실패({e}) → 저장본 사용")
    if len(themes) <= 30:
        themes = load_json(THEME_FILE, {})
    idx = {}
    for name, codes in themes.items():
        for c in codes:
            idx.setdefault(str(c).zfill(6), []).append(name)
    print(f"  네이버 테마 {len(themes)}개 / 종목 {len(idx)}개")
    _theme_idx = idx
    return idx


def krx_industry(code: str) -> str:
    global _krx_desc
    try:
        if _krx_desc is None:
            import FinanceDataReader as fdr
            _krx_desc = fdr.StockListing("KRX-DESC")
            _krx_desc["Code"] = _krx_desc["Code"].astype(str).str.zfill(6)
            _krx_desc = _krx_desc.drop_duplicates("Code").set_index("Code")
        if code in _krx_desc.index:
            v = _txt(_krx_desc.loc[code].get("Industry"))
            return "" if v in BAD_SECTOR else v
    except Exception:
        _krx_desc = pd.DataFrame()
    return ""


def classify(code: str):
    """(섹터, 테마목록) — 섹터는 SECTOR_RULES 순서대로 첫 번째로 맞는 것"""
    themes = theme_index().get(code, [])
    for kws, label in SECTOR_RULES:
        for i, n in enumerate(themes):
            if any(k in n for k in kws):
                return label, [n] + [t for t in themes if t != n][:4]
    if themes:
        return themes[0], themes[:5]
    return krx_industry(code) or "기타", []


def get_sector(code: str, cache: dict) -> str:
    sector, themes = classify(code)
    cache[code] = {"sector": sector, "themes": themes}
    return sector


# ───────── 4. 차트 데이터 ─────────
def fetch_daily(code: str, start: dt.date, end: dt.date) -> pd.DataFrame:
    try:
        import FinanceDataReader as fdr
        df = fdr.DataReader(code, start.isoformat(), end.isoformat())
        if df is not None and not df.empty:
            return df[["Open", "High", "Low", "Close", "Volume"]]
    except Exception as e:
        print(f"  FDR 일봉 실패 {code}: {e}")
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


def add_hit(r, day, hits, seen, sectors, new_hits):
    key = (day.isoformat(), r["code"])
    if key in seen:
        old = next((h for h in hits if (h["date"], h["code"]) == key), None)
        if old is None or not old.get("est") or r.get("est"):
            return
        hits.remove(old)          # 추정치였던 기록을 정확한 값으로 교체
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
    if r.get("est"):
        h["est"] = True
    hits.append(h)
    new_hits.append(h)
    seen.add(key)
    print(f"   + {h['date']} {h['name']} 몸통 +{h['body_pct']}% {h['amount'] / 1e8:,.0f}억"
          + (" (추정)" if h.get("est") else ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=os.getenv("SCAN_DATE") or "")
    ap.add_argument("--backfill-from", default=os.getenv("BACKFILL_FROM") or "")
    args = ap.parse_args()

    now = dt.datetime.now(KST)
    today = now.date()
    parse = lambda s: dt.datetime.strptime(s.replace("-", ""), "%Y%m%d").date()

    hits = load_json(HITS_FILE, [])
    seen = {(h["date"], h["code"]) for h in hits}
    sectors = load_json(SECTOR_FILE, {})
    new_hits = []
    backfill = bool(args.backfill_from or args.date)

    if backfill:
        start = parse(args.backfill_from or args.date)
        end = parse(args.date) if args.date and not args.backfill_from else today
        print(f"[{start} ~ {end}] 과거 스캔")
        found = scan_history(start, end)
        if not found.empty:
            found = find_hits(found)
            for _, r in found.sort_values("date").iterrows():
                add_hit(r, r["date"], hits, seen, sectors, new_hits)
    # 최근 거래일은 항상 정확한 거래대금으로 스캔 (과거 스캔 때 추정치였으면 교체)
    asof = latest_trading_day()
    if asof == today and now.hour < 16:
        print("장 마감 전이라 최근 거래일 스캔은 건너뜁니다.")
    elif not args.date or args.backfill_from or parse(args.date) == asof:
        print(f"[{asof}] 스캔 (최근 거래일)")
        found = pd.DataFrame()
        if listing_is_final(asof):
            snap = listing_today()
            found = find_hits(snap)
            print(f"  전체 {len(snap)}종목 중 {len(found)}종목 포착")
        elif asof < today:
            print("  마감 시세 파일이 없어서 종목별 일봉으로 추정합니다.")
            found = scan_history(asof, asof)
            if not found.empty:
                found = find_hits(found)
        else:
            print("  마감 시세가 아직 안 올라와서 건너뜁니다. 다음 예약 때 다시 확인합니다.")
        for _, r in found.iterrows():
            add_hit(r, asof, hits, seen, sectors, new_hits)

    # 섹터·테마는 매번 최신 규칙으로 다시 매김 (빠름)
    for h in hits:
        h["sector"], h["themes"] = classify(h["code"])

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
