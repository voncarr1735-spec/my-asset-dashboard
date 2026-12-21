// 오프라인·느린 네트워크 대비 서비스 워커
// - 앱 화면(index.html): 항상 최신을 먼저 받고(네트워크 우선), 3초 안에 못 받거나 오프라인이면 저장본으로 즉시 열기
// - 아이콘·manifest: 저장본 우선
// - 종목 사전(tickers*.json): 저장본으로 바로 쓰고 뒤에서 새로 받아 둠
// - 시세 데이터(data.json 등)는 건드리지 않음 (앱이 자체적으로 최신/저장본을 관리)
const CACHE = 'mad-shell-v2';
const SHELL = ['./', './index.html', './manifest.json', './icon.svg', './icons/icon-192.png', './icons/apple-touch-icon.png'];

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).catch(() => {}).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k.startsWith('mad-') && k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function networkFirst(e, req, cacheKey, timeoutMs) {
  return caches.open(CACHE).then(cache => new Promise(resolve => {
    let settled = false;
    const fromCache = () => cache.match(cacheKey, { ignoreSearch: true }).then(r => r || cache.match('./index.html'));
    const timer = setTimeout(() => {
      fromCache().then(r => { if (r && !settled) { settled = true; resolve(r); } });
    }, timeoutMs);
    const net = fetch(req).then(res => {
      clearTimeout(timer);
      if (res && res.ok) {
        const put = cache.put(cacheKey, res.clone()).catch(() => {});
        if (!settled) { settled = true; resolve(res); }
        return put;
      }
      return fromCache().then(hit => {
        if (!settled) { settled = true; resolve(hit || res); }
      });
    }).catch(() => {
      clearTimeout(timer);
      return fromCache().then(r => { if (!settled) { settled = true; resolve(r || Response.error()); } });
    });
    e.waitUntil(net);
  }));
}

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  const path = url.pathname;

  if (req.mode === 'navigate' || path.endsWith('/index.html')) {
    e.respondWith(networkFirst(e, req, './', 3000));
    return;
  }
  if (path.endsWith('/manifest.json') || path.endsWith('/icon.svg') || path.includes('/icons/')) {
    e.respondWith(caches.open(CACHE).then(c => c.match(req, { ignoreSearch: true }).then(hit => hit || fetch(req).then(res => {
      if (res.ok) c.put(req, res.clone()).catch(() => {});
      return res;
    }))));
    return;
  }
  if (/\/tickers(_master)?\.json$/.test(path)) {
    const key = url.origin + path;
    e.respondWith(caches.open(CACHE).then(c => c.match(key, { ignoreSearch: true }).then(hit => {
      const net = fetch(req).then(res => {
        if (res.ok) c.put(key, res.clone()).catch(() => {});
        return res;
      }).catch(() => hit || Response.error());
      if (hit) {
        e.waitUntil(net);
        return hit;
      }
      return net;
    })));
  }
  // 그 외(data.json, longterm.json 등)는 기본 네트워크 동작
});
