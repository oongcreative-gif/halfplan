# 거래대금 강양봉 스캐너

**조건**: 거래대금 2000억 이상 · 몸통(시가→종가) +8% 이상 양봉 (KOSPI + KOSDAQ)
**표시**: 차트(일봉 + 20/60일선 + 거래량, 포착일 화살표), 포착일, 거래대금, 시가총액, 섹터(네이버 업종)

## 처음 설정
1. GitHub에서 새 Public 저장소 만들기 → 이 폴더 파일 전부 업로드 (`.github` 폴더 포함)
2. Settings → Actions → General → Workflow permissions → **Read and write** 선택 후 저장
3. Settings → Pages → Source: **Deploy from a branch**, Branch: `main` / `(root)` 저장
4. Actions 탭 → "거래대금 양봉 스캔" → Run workflow
   - `backfill_from`에 `20260801` 넣으면 8월부터 지금까지 쌓임 (첫 1회만)
5. 이후엔 평일 16:10(한국시간)에 자동 스캔

## 텔레그램 알림 (선택)
Settings → Secrets and variables → Actions 에 `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` 추가하면 새 포착 종목을 보내줌.

## 조건 바꾸기
`scan.py` 맨 위 `MIN_AMOUNT`(억 단위), `MIN_CHANGE`(몸통 %) 숫자만 수정.
