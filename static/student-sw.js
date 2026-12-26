// Elimu Hub Learner Portal service worker — scoped specifically to
// /student/ so it coexists independently from the main staff/admin PWA
// registered elsewhere on the same site.
//
// Same deliberately conservative caching strategy as the main app's
// service worker: this portal shows a learner's actual marks and fee
// balances. Caching those and showing them stale later would be
// actively harmful — worse than the page simply failing visibly when
// there's no connection. Only the manifest and icons are cached; every
// real page (login, dashboard, and anything added to it later) always
// goes straight to the network.

const CACHE_NAME = 'elimu-learner-static-v2';
const OFFLINE_PAGE = '/static/offline.html';
const STATIC_ASSETS = [
    OFFLINE_PAGE,
    '/static/student-manifest.json',
    '/static/icon-192.png',
    '/static/icon-512.png',
    '/static/icon-512-maskable.png',
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS))
    );
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((names) =>
            Promise.all(
                names.filter((name) => name.startsWith('elimu-learner-static-') && name !== CACHE_NAME).map((name) => caches.delete(name))
            )
        ).then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    const url = new URL(event.request.url);
    // Pages still always come from the network. Only when that fails is the
    // offline notice shown; no page containing records is ever stored.
    if (event.request.mode === 'navigate' && event.request.method === 'GET') {
        event.respondWith(
            fetch(event.request).catch(() => caches.match(OFFLINE_PAGE))
        );
        return;
    }
    if (STATIC_ASSETS.includes(url.pathname)) {
        event.respondWith(
            caches.match(event.request).then((cached) => cached || fetch(event.request))
        );
    }
    // Everything else (every real learner-portal page) passes straight
    // through untouched, exactly as if there were no service worker.
});
