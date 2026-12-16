# Cloudflare Workers (무료 0원) + 한국투자증권 KIS Open API 실시간 시세 연동 가이드

브라우저 대시보드에서 열자마자 **0.5~1초 만에 국내·미국 실시간 체결가**를 띄우기 위한 무료 중계 서버 설정 가이드입니다.

- **비용**: **월 0원** (Cloudflare Workers Free 일 10만 회 무료 + KV 일 10만 읽기 무료 + KIS Open API 0원)
- **보안**: 이 Worker 코드에는 주문 API가 없으며(조회 전용), `KIS_APP_KEY` / `KIS_APP_SECRET`는 Cloudflare 암호화 Secrets에만 보관됩니다.
- ⚠️ **주의**: 코드가 조회만 할 뿐, **App Key 자체는 주문도 가능한 키**입니다. 키가 새면 같은 계좌로 주문이 나갈 수 있으니 절대 코드·채팅·스크린샷에 노출하지 말고, 이 키를 발급한 계좌에는 큰돈을 두지 마세요.

---

## 1단계: 한국투자증권 KIS Open API 키 발급 (5분 · 0원)
1. 스마트폰 **`한국투자`** 앱에서 계좌 보유 확인(없으면 비대면 개설, 잔고 0원 OK)
2. [KIS Developers 포털](https://apiportal.koreainvestment.com/) 로그인 → **`API 신청`**
3. **실전투자 App Key / App Secret** 발급 *(모의투자는 초당 1건 제한이라 **실전투자 키(초당 18건)**를 권장합니다. 잔고 0원 계좌로도 시세 조회는 됩니다. 키 자체는 주문이 가능하므로 시세 조회 전용 계좌를 따로 쓰는 것을 권장합니다)*

## 2단계: Cloudflare Workers 무료 배포 (3분 · 0원 · 카드 불필요)
1. [Cloudflare 대시보드](https://dash.cloudflare.com/) 무료 가입 & 로그인
2. 왼쪽 메뉴 **`Compute (Workers)` → `Workers & Pages`** → **`Create`** → **`Create Worker`**
3. 이름: `my-asset-live` 입력 → **`Deploy`** 클릭
4. 생성된 Worker 화면에서 **`Edit code`** 클릭 → 기존 코드를 지우고 이 폴더의 [`worker.js`](./worker.js) 내용을 그대로 붙여넣기 → 우측 상단 **`Deploy`** 클릭
5. 뒤로 나와 Worker의 **`Settings` → `Variables and Secrets`** → **`Add`** 로 아래 2개(또는 3개) 등록:
   - `KIS_APP_KEY` *(Type: **Secret**)*: 1단계에서 발급받은 App Key
   - `KIS_APP_SECRET` *(Type: **Secret**)*: 1단계에서 발급받은 App Secret
   - **(강력 권장)** `SHARED_SECRET` *(Type: **Secret**)*: 나만 호출할 비밀번호. 설정하지 않으면 Worker 주소를 아는 누구나 내 KIS 호출 한도를 쓸 수 있습니다. 추측하기 어려운 긴 문자열로 정하세요
6. *(권장 · 무료)* 토큰을 20시간 안전 보관하려면:
   - 왼쪽 메뉴 **`Storage & Databases` → `KV`** → **`Create a namespace`** (`KIS_CACHE`)
   - Worker의 **`Settings` → `Bindings`** → **`Add`** → **`KV Namespace`** → Variable name: `KIS_CACHE`, Namespace: `KIS_CACHE` 연결 후 저장
7. Worker 상단에 표시된 주소(예: `https://my-asset-live.내서브도메인.workers.dev`)를 복사!

## 3단계: 내 대시보드 `⚙️`에 주소 입력 (10초)
1. https://voncarr1735-spec.github.io/my-asset-dashboard/ → 우측 상단 **`⚙️`** 클릭
2. **`⚡ 실시간 시세 서버 URL (Cloudflare Worker)`** 칸에 2단계에서 복사한 주소 입력 (+ `SHARED_SECRET` 설정했다면 비밀번호도 입력) → **`저장`**
3. 이제 대시보드를 열거나 **`⚡ 수집`**을 누를 때마다 **1초 만에 국내·미국 실시간 KIS 체결가**가 바로 반영됩니다!

---

## (선택) Worker 코드 업데이트 방법
`worker.js`가 개선되면 Cloudflare 대시보드 → Worker(`my-asset-live`) → **`Edit code`** → 기존 코드를 지우고 새 [`worker.js`](./worker.js) 내용을 붙여넣기 → **`Deploy`** 하면 끝입니다. (Secrets·KV 설정은 그대로 유지됩니다)

2026-12 개선 내용:
- KIS 초당 호출 한도에 맞춰 **초당 15건으로 나눠 요청** + 한도 초과 응답 시 1회 재시도 → 종목이 많아도 일부가 조용히 빠지지 않음
- 미국 종목 거래소(NAS/NYS/AMS)를 **한 번 찾으면 기억** → 다음부터 1번 요청으로 끝 (KV 연결 시 30일 유지)
- Cloudflare 무료 한도(요청당 50 subrequest) 안전 보호: 요청당 합산 35종목 상한 + 대시보드에서 25종목 초과 시 자동 분할 병렬 조회
- 수동 **`🟢 실시간`** 클릭 시 `?fresh=1`로 20초 캐시를 우회해 즉시 최신 체결가 반영 (자동 갱신은 20초 엣지 캐시 유지)
- 환율을 **Yahoo 시장환율(장중 실시간, 45초 메모리 캐시)**로 조회 → 대시보드 환율도 실시간 반영 (실패 시 기존처럼 수집 데이터 환율 유지)
- 응답에 `failed`(조회 실패 종목) 포함 → 대시보드 배지가 `🟡 실시간 일부`로 정확히 표시

> 업데이트하지 않아도 대시보드는 기존 Worker와 그대로 동작합니다.
