# 내 금융자산 포트폴리오 & TQQQ 200일선 대시보드

국내·미국 주식, ISA 절세 배당, TQQQ–SPYM–SGOV(QQQ SMA200 ±2%) 추세매매 엔진, Gemini 상위 모델 기반 4대 정밀분석을 통합한 **무료 GitHub Actions + GitHub Pages 모바일 웹 대시보드**입니다.

> 향후 **개인연금(연금저축펀드) · 퇴직연금(IRP/DC)** 계좌까지 확장할 수 있도록 계좌 타입(`GENERAL`, `ISA`, `PENSION`, `IRP`) 기반으로 설계되어 있습니다.

---

## 주요 기능

1. **자동완성 종목 검색 & 배당 자동 연동**
   - 국내(KOSPI/KOSDAQ/국내상장 ETF) 및 미국 주요 종목/ETF 검색 자동완성
   - `yfinance` + 공식 환율 API(`Frankfurter / open.er-api`)로 현재가·전일 대비·연간 배당금·배당 지급월·52주 고저·RSI(14)·20일 변동성 자동 수집 *(추후 한국투자증권 KIS Open API 선택 연동 지원)*
2. **도미노(DOMINO) 스타일 전용 `💰 배당` 탭 & ISA 세금 설정**
   - 연간·월평균 예상 배당금, 포트폴리오 배당수익률, 1~12월 월별 예상 배당 막대그래프
   - **ISA 계좌 체크** 종목은 배당세 비과세(0%) / 9.9% 분리과세 / 15.4% 설정 지원 및 **ISA 절세액** 자동 산출
3. **자산 비중 차트 선택권**
   - `▬ 막대` ↔ `🍩 원그래프(도넛)` 전환 + `종목별` / `국내·미국별` / `계좌별(일반·ISA)` 전환
4. **관심종목 관리 & 원클릭 보유 전환**
   - 목표 매수가 괴리율 추적, 근접 배지, `🛒 보유 전환` 원클릭 모달
5. **TQQQ–SPYM–SGOV 추세매매 분석 탭 (`🎯 200일선`)**
   - `QQQ` 종가 vs `SMA200` vs `+2%` 상단 진입선 / `-2%` 하단 청산선 실시간 상태 머신 (`CASH` / `ENTERING` / `INVESTED`)
   - 3일 분할 진입, 단계별 수익실현(`+10%, +25%, +50%` 10% / `+100%, +200%, +400%, +800%` 50%), Peak 대비 `-25%` 트레일링 스탑 모니터
   - `QLD + TQQQ` 합산 나스닥100 레버리지 노출도 통합 관리
6. **Gemini 상위 모델 기반 4대 정밀분석 (`🤖 AI 분석`)**
   - 집중도 및 자산 배분 / 성장 / 환율 / 변동성 대응 및 안정성 4대 진단
   - 모델 선택 지원: `gemini-4-hydrogen`(무료 티어) · `gemini-3.8-flash`(무료) · `gemini-4-argon` · `gemini-4-neon` · `gemini-4-carbon` + 키 미입력 시 내장 정량 분석 엔진 즉시 작동

---

## 빠른 배포 가이드 (GitHub Pages 무료 호스팅)

1. 이 폴더를 본인 GitHub 저장소에 푸시합니다. (Public 저장소는 GitHub Actions 무제한 무료 + GitHub Pages 무료)
2. **GitHub 저장소 → `Settings → Pages`** → Source: **`Deploy from a branch`**, Branch: **`main` / `/docs`** 저장.
3. *(선택)* 텔레그램 200일선 시그널·마감 알림을 받으려면 **`Settings → Secrets and variables → Actions`**에 아래 시크릿 등록:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - *(선택)* `KIS_APP_KEY`, `KIS_APP_SECRET` (한국투자증권 공식 장중 시세 사용 시)
4. 웹 대시보드 우측 상단 `⚙️`에서:
   - **Gemini API Key** 입력 시 상위 모델 정밀분석 즉시 사용 (내 기기 `localStorage`에만 저장)
   - **GitHub Fine-grained PAT** (`Actions: Read and write` + `Contents: Read and write`) 입력 시 `⚡ 지금 수집` 원터치 갱신 및 신규 추가 종목 자동 추적 동기화 지원

> **보안 원칙**: 내 보유 수량·매수 평단가·자산 총액은 **내 기기의 `localStorage`에만 저장**되며, GitHub Public 저장소에는 종목의 공개 시세·배당·지표(`docs/data.json`)만 기록됩니다.
