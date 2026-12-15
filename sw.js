// Service worker — застосунок ставиться як додаток і працює офлайн.
// Стратегія: код (html/js) — мережа-перша (оновлення видно одразу), статика — кеш-перша.
// API flespi НЕ кешуємо — дані завжди свіжі.
const CACHE = 'avtopark-v112';
const SHELL_LOCAL = [
  './',
  './index.html',
  './app.js',
  './manifest.json',
  './icons/icon-192.png',
  './icons/icon-512.png'
];
const SHELL_CDN = [
  'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css',
  'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js'
];

self.addEventListener('install', e => {
  // addAll атомарний: недоступний unpkg раніше валив УСТАНОВКУ ЦІЛКОМ (новий SW не активувався,
  // старий код жив у кеші далі). Локальна оболонка — обовʼязкова, CDN — як вийде.
  // cache:'reload' — повз HTTP-кеш браузера: GitHub Pages віддає файли з max-age=600, і новий SW
  // інакше міг покласти у свій кеш СТАРИЙ app.js (а застосунок — крутити його ще до 10 хв).
  e.waitUntil(
    caches.open(CACHE).then(c =>
      c.addAll(SHELL_LOCAL.map(u => new Request(u, { cache: 'reload' }))).then(() =>
        Promise.allSettled(SHELL_CDN.map(u => c.add(u)))
      )
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const url = e.request.url;

  // version.txt — маркер свіжості коду: НІКОЛИ не з кешу, інакше застосунок не дізнається про оновлення
  if (url.includes('version.txt')) {
    e.respondWith(fetch(e.request, { cache: 'no-store' }).catch(() => new Response('', { status: 503 })));
    return;
  }
  // дані flespi та геокодування — завжди з мережі, без кешу
  if (url.includes('flespi.io') || url.includes('/trek/') || url.includes('nominatim')) {
    e.respondWith(fetch(e.request).catch(() => new Response('', { status: 503 })));
    return;
  }
  // тайли карт — мережа, без кешу
  if (url.includes('tile') || url.includes('google.com/vt')) {
    e.respondWith(fetch(e.request).catch(() => new Response('', { status: 503 })));
    return;
  }
  // НАШ КОД: спершу з кешу (миттєвий показ), оновлення підтягуємо у фоні.
  // Раніше було «мережа-перша» — і кожне відкриття чекало завантаження app.js (150 КБ)
  // перед першим пікселем; на слабкій мережі це секунди білого екрана.
  // Свіжість гарантує окремий механізм: застосунок питає version.txt (повз кеш) і сам
  // перезавантажується, коли на сервері новіша версія.
  if (url.startsWith(self.location.origin) && (url.endsWith('.html') || url.endsWith('.js') || url.endsWith('/') || url.endsWith('.json'))) {
    e.respondWith(
      caches.match(e.request, { ignoreSearch: true }).then(cached => {
        const net = fetch(e.request).then(r => {
          if (r.ok) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)).catch(()=>{}); }
          return r;
        }).catch(() => cached || (e.request.mode === 'navigate' ? caches.match('./index.html') : Response.error()));
        return cached || net;   // є в кеші — віддаємо ОДРАЗУ, мережа оновить кеш у фоні
      })
    );
    return;
  }
  // решта (leaflet cdn, іконки) — кеш-перша, і докладаємо в кеш при першому вдалому фетчі
  // (якщо install не зміг покласти CDN-файли, вони закешуються тут при першому онлайн-використанні)
  e.respondWith(
    caches.match(e.request).then(r => r || fetch(e.request).then(resp => {
      if (resp && resp.ok) { const copy = resp.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)).catch(()=>{}); }
      return resp;
    }))
  );
});
