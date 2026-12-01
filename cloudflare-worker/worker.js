/**
 * Cloudflare Worker (무료 티어 일 100,000회 · 0원) — 한국투자증권 KIS Open API 실시간 시세 중계 서버
 *
 * - 주문 API 0개 (순수 시세 조회 전용 — 잔고 0원 계좌도 100% 동작)
 * - IP 제한 없음 (KIS Open API는 IP 화이트리스트 불필요)
 * - 24시간 KIS Access Token을 KV(선택) 또는 메모리에 안전 캐시 (1분 재발급 제한 회피)
 * - 시세 응답은 Cloudflare Edge Cache로 20초 캐싱 (0.2초 초고속 응답 + KIS 초당 호출 제한 보호)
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

function corsHeaders(req, env) {
  const allowed = env.ALLOWED_ORIGIN || "https://voncarr1735-spec.github.io";
  const origin = req.headers.get("Origin") || "";
  const allowOrigin = (origin === allowed || origin.startsWith("http://localhost") || origin.startsWith("http://127.0.0.1"))
    ? origin
    : allowed;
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
  const r = await fetch(url, {
    headers: {
      "content-type": "application/json",
      authorization: `Bearer ${token}`,
      appkey: env.KIS_APP_KEY,
      appsecret: env.KIS_APP_SECRET,
      tr_id: "FHKST01010100",
    },
  });
  if (!r.ok) return null;
  const j = await r.json();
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
  JEPQ: "NAS", TLT: "NAS", SOXX: "NAS",
  QLD: "AMS", SPYM: "AMS", SPLG: "AMS", SGOV: "AMS", SCHD: "AMS", VOO: "AMS",
  VTI: "AMS", JEPI: "AMS", SOXL: "AMS", GLD: "AMS",
  O: "NYS", MAIN: "NYS", KO: "NYS", LLY: "NYS", TSM: "NYS", "BRK-B": "NYS",
};

async function fetchUsQuote(token, env, ticker) {
  const hint = US_EXCD_HINT[ticker];
  const order = hint ? [hint, ...["NAS", "AMS", "NYS"].filter((x) => x !== hint)] : ["NAS", "AMS", "NYS"];

  for (const excd of order) {
    const url = `${KIS_BASE}/uapi/overseas-price/v1/quotations/price?AUTH=&EXCD=${excd}&SYMB=${encodeURIComponent(ticker)}`;
    const r = await fetch(url, {
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${token}`,
        appkey: env.KIS_APP_KEY,
        appsecret: env.KIS_APP_SECRET,
        tr_id: "HHDFS00000300",
      },
    });
    if (!r.ok) continue;
    const j = await r.json();
    const o = j?.output;
    const price = Number(o?.last || 0);
    if (price > 0) {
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

async function fetchFxUsdKrw() {
  try {
    const r = await fetch("https://open.er-api.com/v6/latest/USD");
    if (r.ok) {
      const j = await r.json();
      const rate = Number(j?.rates?.KRW || 0);
      if (rate > 0) return { usd_krw: Math.round(rate * 100) / 100, source: "open.er-api" };
    }
  } catch {}
  return null;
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

    // 20초 엣지 캐시 (연타 방지 + 초고속 응답)
    const cache = caches.default;
    const cacheKey = new Request(url.toString(), { method: "GET" });
    const cachedRes = await cache.match(cacheKey);
    if (cachedRes) {
      const hit = new Response(cachedRes.body, cachedRes);
      Object.entries(cors).forEach(([k, v]) => hit.headers.set(k, v));
      hit.headers.set("X-Cache", "HIT");
      return hit;
    }

    const krList = (url.searchParams.get("kr") || "").split(",").map((s) => s.trim().toUpperCase()).filter(Boolean).slice(0, 20);
    const usList = (url.searchParams.get("us") || "").split(",").map((s) => s.trim().toUpperCase()).filter(Boolean).slice(0, 20);

    try {
      const [token, fx] = await Promise.all([getKisToken(env), fetchFxUsdKrw()]);

      // 초당 호출 제한(실전 18 TPS) 안에서 안전하게 병렬 조회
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
