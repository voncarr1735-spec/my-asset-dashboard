/**
 * Cloudflare Worker (무료 티어 일 100,000회 · 0원) — 한국투자증권 KIS Open API 실시간 시세 중계 서버
 *
 * - 주문 API 0개 (순수 시세 조회 전용 — 잔고 0원 계좌도 100% 동작)
 * - IP 제한 없음 (KIS Open API는 IP 화이트리스트 불필요)
 * - 24시간 KIS Access Token을 KV(선택) 또는 메모리에 안전 캐시 (1분 재발급 제한 회피)
 * - 시세 응답은 Cloudflare Edge Cache로 20초 캐싱 (0.2초 초고속 응답 + KIS 초당 호출 제한 보호)
 * - KIS 초당 호출 한도(약 20건)를 넘지 않도록 초당 15건으로 나눠 요청 + 한도 초과 응답 시 1회 재시도
 * - 미국 종목 거래소(NAS/NYS/AMS)를 한 번 찾으면 기억(메모리·KV) -> 다음부터 1번 요청으로 끝
 * - 환율: Yahoo 시장환율(장중 실시간) 우선, 실패 시 open.er-api(일 1회 고시)
 * - 응답에 failed(조회 실패 종목) 목록 포함 -> 대시보드가 '실시간 일부'로 정확히 표시
 *
 * [Cloudflare 대시보드 Variables and Secrets 설정]
 *   - KIS_APP_KEY      (Secret): 한국투자증권 실전(권장, 초당 18건) App Key
 *   - KIS_APP_SECRET   (Secret): 한국투자증권 App Secret
 *   - SHARED_SECRET    (Secret, 선택): 내 대시보드만 호출하도록 비밀번호 설정 시 사용
 *   - ALLOWED_ORIGIN   (Variable, 선택): 기본값 "https://voncarr1735-spec.github.io"
 *   - (선택) KV Namespace 바인딩명: KIS_CACHE (토큰 20시간 안전 보관용, 무료 티어 0원)
 */

const KIS_BASE = "https://openapi.koreainvestment.com:9443";
let memToken = null;
let memTokenExp = 0;
let memFx = null;
let memFxExp = 0;
const excdMem = new Map(); // 미국 종목 -> 찾아낸 거래소 코드

// ---- KIS 초당 호출 한도 보호 (실전 약 20건/초 -> 여유 두고 15건/초) ----
const KIS_MAX_PER_SEC = 15;
let kisCallTimes = [];
async function kisSlot() {
  for (;;) {
    const now = Date.now();
    kisCallTimes = kisCallTimes.filter((t) => now - t < 1000);
    if (kisCallTimes.length < KIS_MAX_PER_SEC) {
      kisCallTimes.push(now);
      return;
    }
    await new Promise((r) => setTimeout(r, 1000 - (now - kisCallTimes[0]) + 5));
  }
}
function isRateLimited(status, text) {
  return status === 429 || /EGW00201|초당|거래건수/.test(text || "");
}
// KIS GET 호출: 한도 대기 + 한도 초과 응답이면 1초 뒤 1회 재시도
async function kisGet(url, headers) {
  for (let attempt = 0; attempt < 2; attempt++) {
    await kisSlot();
    let r;
    try {
      r = await fetch(url, { headers, signal: AbortSignal.timeout(6000) });
    } catch {
      if (attempt === 0) continue;
      return null;
    }
    const text = await r.text();
    if (!r.ok || isRateLimited(r.status, r.ok ? "" : text)) {
      if (attempt === 0 && isRateLimited(r.status, text)) {
        await new Promise((res) => setTimeout(res, 1000));
        continue;
      }
      return null;
    }
    try {
      const j = JSON.parse(text);
      if (j && j.rt_cd && j.rt_cd !== "0" && isRateLimited(0, `${j.msg_cd || ""} ${j.msg1 || ""}`) && attempt === 0) {
        await new Promise((res) => setTimeout(res, 1000));
        continue;
      }
      return j;
    } catch {
      return null;
    }
  }
  return null;
}

function corsHeaders(req, env) {
  const allowed = env.ALLOWED_ORIGIN || "https://voncarr1735-spec.github.io";
  const origin = req.headers.get("Origin") || "";
  const isLocal = /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin);
  const allowOrigin = (origin === allowed || isLocal) ? origin : allowed;
  return {
    "Access-Control-Allow-Origin": allowOrigin,
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Api-Secret",
    "Vary": "Origin",
  };
}

async function getKisToken(env) {
  const now = Date.now();
  if (memToken && now < memTokenExp) return memToken;

  // 1) KV 캐시 조회 (바인딩되어 있을 때)
  if (env.KIS_CACHE) {
    try {
      const cached = await env.KIS_CACHE.get("kis_access_token", "json");
      if (cached && cached.token && now < cached.exp) {
        memToken = cached.token;
        memTokenExp = cached.exp;
        return memToken;
      }
    } catch {}
  }

  // 2) KIS 토큰 신규 발급 (24시간 유효 -> 20시간 캐시)
  const r = await fetch(`${KIS_BASE}/oauth2/tokenP`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      grant_type: "client_credentials",
      appkey: env.KIS_APP_KEY,
      appsecret: env.KIS_APP_SECRET,
    }),
  });
  if (!r.ok) {
    const t = await r.text();
    throw new Error(`KIS token error (${r.status}): ${t.slice(0, 120)}`);
  }
  const j = await r.json();
  const token = j.access_token;
  if (!token) throw new Error("KIS access_token missing");

  const exp = now + 20 * 60 * 60 * 1000;
  memToken = token;
  memTokenExp = exp;

  if (env.KIS_CACHE) {
    try {
      await env.KIS_CACHE.put("kis_access_token", JSON.stringify({ token, exp }), { expirationTtl: 72000 });
    } catch {}
  }
  return token;
}

async function fetchKrQuote(token, env, ticker) {
  const url = `${KIS_BASE}/uapi/domestic-stock/v1/quotations/inquire-price?fid_cond_mrkt_div_code=J&fid_input_iscd=${encodeURIComponent(ticker)}`;
  const j = await kisGet(url, {
    "content-type": "application/json",
    authorization: `Bearer ${token}`,
    appkey: env.KIS_APP_KEY,
    appsecret: env.KIS_APP_SECRET,
    tr_id: "FHKST01010100",
  });
  const o = j?.output;
  const price = Number(o?.stck_prpr || 0);
  if (!price) return null;
  return {
    ticker,
    market: "KR",
    price,
    day_pct: Number(o?.prdy_ctrt || 0),
    source: "KIS 실시간",
  };
}

// 미국 주요 ETF/주식의 거래소 코드 힌트 (KIS 해외현재가는 NAS/NYS/AMS 구분 필요)
const US_EXCD_HINT = {
  QQQ: "NAS", TQQQ: "NAS", QQQM: "NAS", NVDA: "NAS", AAPL: "NAS", MSFT: "NAS",
  GOOGL: "NAS", AMZN: "NAS", META: "NAS", TSLA: "NAS", AVGO: "NAS", PLTR: "NAS",
  JEPQ: "NAS", TLT: "NAS", SOXX: "NAS", GPIQ: "NAS",
  QLD: "AMS", SPYM: "AMS", SPLG: "AMS", SGOV: "AMS", SCHD: "AMS", VOO: "AMS",
  VTI: "AMS", JEPI: "AMS", SOXL: "AMS", GLD: "AMS",
  O: "NYS", MAIN: "NYS", KO: "NYS", LLY: "NYS", TSM: "NYS", "BRK-B": "NYS",
};

async function knownExcd(env, ticker) {
  if (excdMem.has(ticker)) return excdMem.get(ticker);
  if (env.KIS_CACHE) {
    try {
      const v = await env.KIS_CACHE.get(`excd:${ticker}`);
      if (v) {
        excdMem.set(ticker, v);
        return v;
      }
    } catch {}
  }
  return US_EXCD_HINT[ticker] || null;
}

async function rememberExcd(env, ticker, excd) {
  if (excdMem.get(ticker) === excd) return;
  excdMem.set(ticker, excd);
  if (env.KIS_CACHE && US_EXCD_HINT[ticker] !== excd) {
    try {
      await env.KIS_CACHE.put(`excd:${ticker}`, excd, { expirationTtl: 60 * 60 * 24 * 30 });
    } catch {}
  }
}

async function fetchUsQuote(token, env, ticker) {
  const hint = await knownExcd(env, ticker);
  const order = hint ? [hint, ...["NAS", "AMS", "NYS"].filter((x) => x !== hint)] : ["NAS", "AMS", "NYS"];

  for (const excd of order) {
    const url = `${KIS_BASE}/uapi/overseas-price/v1/quotations/price?AUTH=&EXCD=${excd}&SYMB=${encodeURIComponent(ticker)}`;
    const j = await kisGet(url, {
      "content-type": "application/json",
      authorization: `Bearer ${token}`,
      appkey: env.KIS_APP_KEY,
      appsecret: env.KIS_APP_SECRET,
      tr_id: "HHDFS00000300",
    });
    const o = j?.output;
    const price = Number(o?.last || 0);
    if (price > 0) {
      await rememberExcd(env, ticker, excd);
      return {
        ticker,
        market: "US",
        price,
        day_pct: Number(o?.rate || 0),
        excd,
        source: `KIS 실시간(${excd})`,
      };
    }
  }
  return null;
}

async function fetchFxUsdKrw(forceFresh = false) {
  const now = Date.now();
  if (!forceFresh && memFx && now < memFxExp) return memFx;
  // 1) Yahoo 시장환율 (장중 실시간으로 움직임) — 대시보드는 live:true 환율만 덮어씀
  try {
    const r = await fetch("https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?interval=1m&range=1d", {
      headers: { "User-Agent": "Mozilla/5.0 (compatible; asset-dashboard-live/1.0)", Accept: "application/json" },
      signal: AbortSignal.timeout(4000),
    });
    if (r.ok) {
      const j = await r.json();
      const rate = Number(j?.chart?.result?.[0]?.meta?.regularMarketPrice || 0);
      if (rate > 800 && rate < 2500) {
        const res = { usd_krw: Math.round(rate * 100) / 100, source: "Yahoo 시장환율(KRW=X)", live: true };
        memFx = res; memFxExp = now + 45000;
        return res;
      }
    }
  } catch {}
  // 2) open.er-api (하루 1회 고시값 -> live:false, 대시보드는 수집 데이터 환율을 유지)
  try {
    const r = await fetch("https://open.er-api.com/v6/latest/USD", { signal: AbortSignal.timeout(4000) });
    if (r.ok) {
      const j = await r.json();
      const rate = Number(j?.rates?.KRW || 0);
      if (rate > 0) {
        const res = { usd_krw: Math.round(rate * 100) / 100, source: "open.er-api", live: false };
        memFx = res; memFxExp = now + 60000;
        return res;
      }
    }
  } catch {}
  return memFx || null;
}

export default {
  async fetch(req, env, ctx) {
    const cors = corsHeaders(req, env);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });

    // 선택적 공유 비밀번호 검증
    if (env.SHARED_SECRET) {
      const sent = req.headers.get("X-Api-Secret") || new URL(req.url).searchParams.get("secret") || "";
      if (sent !== env.SHARED_SECRET) {
        return new Response(JSON.stringify({ error: "Unauthorized" }), {
          status: 401,
          headers: { ...cors, "Content-Type": "application/json" },
        });
      }
    }

    if (!env.KIS_APP_KEY || !env.KIS_APP_SECRET) {
      return new Response(JSON.stringify({ error: "KIS_APP_KEY / KIS_APP_SECRET not configured" }), {
        status: 500,
        headers: { ...cors, "Content-Type": "application/json" },
      });
    }

    const url = new URL(req.url);
    if (url.pathname === "/health") {
      return new Response(JSON.stringify({ ok: true, service: "kis-live-proxy" }), {
        headers: { ...cors, "Content-Type": "application/json" },
      });
    }

    // 20초 엣지 캐시 (연타 방지 + 초고속 응답, 수동 '🟢 실시간' 클릭 시 fresh=1로 캐시 우회)
    const forceFresh = url.searchParams.get("fresh") === "1";
    const cacheUrl = new URL(url.toString());
    cacheUrl.searchParams.delete("fresh");
    cacheUrl.searchParams.delete("secret");
    const cache = caches.default;
    const cacheKey = new Request(cacheUrl.toString(), { method: "GET" });
    if (!forceFresh) {
      const cachedRes = await cache.match(cacheKey);
      if (cachedRes) {
        const hit = new Response(cachedRes.body, cachedRes);
        Object.entries(cors).forEach(([k, v]) => hit.headers.set(k, v));
        hit.headers.set("X-Cache", "HIT");
        return hit;
      }
    }

    // Cloudflare 무료 티어(요청당 50 subrequest) 안전 상한: 합산 최대 35종목 (클라이언트가 25개씩 자동 분할 호출)
    const rawKr = (url.searchParams.get("kr") || "").split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
    const rawUs = (url.searchParams.get("us") || "").split(",").map((s) => s.trim().toUpperCase()).filter(Boolean);
    const MAX_TOTAL = 35;
    const krList = rawKr.slice(0, MAX_TOTAL);
    const usList = rawUs.slice(0, Math.max(0, MAX_TOTAL - krList.length));

    try {
      const [token, fx] = await Promise.all([getKisToken(env), fetchFxUsdKrw(forceFresh)]);

      // 초당 호출 제한 안에서 병렬 조회 (kisGet이 초당 15건으로 자동 조절)
      const quotes = {};
      const tasks = [
        ...krList.map((tk) => fetchKrQuote(token, env, tk)),
        ...usList.map((tk) => fetchUsQuote(token, env, tk)),
      ];
      const results = await Promise.allSettled(tasks);
      for (const res of results) {
        if (res.status === "fulfilled" && res.value) {
          quotes[res.value.ticker] = res.value;
        }
      }

      const nowKst = new Date(Date.now() + 9 * 3600 * 1000).toISOString().replace("T", " ").slice(0, 16) + " KST";
      const body = JSON.stringify({
        ok: true,
        updated_kst: nowKst,
        fx,
        count: Object.keys(quotes).length,
        failed: [...krList, ...usList].filter((tk) => !quotes[tk]),
        quotes,
      });

      const response = new Response(body, {
        headers: {
          ...cors,
          "Content-Type": "application/json",
          "Cache-Control": "public, max-age=20",
          "X-Cache": "MISS",
        },
      });
      ctx.waitUntil(cache.put(cacheKey, response.clone()));
      return response;
    } catch (err) {
      return new Response(JSON.stringify({ ok: false, error: String(err.message || err) }), {
        status: 502,
        headers: { ...cors, "Content-Type": "application/json" },
      });
    }
  },
};
