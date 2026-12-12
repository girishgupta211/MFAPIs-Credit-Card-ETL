"use strict";

const CACHE_NAME = "indiacards-v1";
const CACHE_PREFIX = "indiacards-";

const CORE_SHELL_ASSETS = [
  "./",
  "./index.html",
  "./manifest.json",
  "./icon.svg",
];

const BASE_PATH = new URL("./", self.location.href).pathname;

function isCacheableResponse(response) {
  return Boolean(
    response &&
      response.ok &&
      (response.type === "basic" || response.type === "default")
  );
}

function isDataJsonRequest(url) {
  return (
    url.pathname.startsWith(`${BASE_PATH}data/`) &&
    url.pathname.endsWith(".json")
  );
}

function isNavigationRequest(request) {
  const acceptHeader = request.headers.get("accept") || "";
  return (
    request.mode === "navigate" ||
    request.destination === "document" ||
    acceptHeader.includes("text/html")
  );
}

function createOfflineResponse(isJson) {
  if (isJson) {
    return new Response(JSON.stringify({ error: "offline" }), {
      status: 503,
      statusText: "Service Unavailable",
      headers: { "Content-Type": "application/json; charset=utf-8" },
    });
  }
  return new Response("Offline", {
    status: 503,
    statusText: "Service Unavailable",
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
}

async function networkFirst(request, options) {
  const { fallbackToShell = false, isJson = false } = options;
  const cache = await caches.open(CACHE_NAME);

  try {
    const networkResponse = await fetch(request);
    if (isCacheableResponse(networkResponse)) {
      await cache.put(request, networkResponse.clone()).catch(() => {});
      return networkResponse;
    }

    if (networkResponse.status >= 500) {
      const cachedResponse = await cache.match(request);
      if (cachedResponse) {
        return cachedResponse;
      }
    }

    return networkResponse;
  } catch (_err) {
    const cachedResponse = await cache.match(request);
    if (cachedResponse) {
      return cachedResponse;
    }

    if (fallbackToShell) {
      const shellResponse =
        (await cache.match("./index.html")) || (await cache.match("./"));
      if (shellResponse) {
        return shellResponse;
      }
    }

    return createOfflineResponse(isJson);
  }
}

async function staleWhileRevalidate(request, event) {
  const cache = await caches.open(CACHE_NAME);
  const cachedResponse = await cache.match(request);

  const networkPromise = fetch(request)
    .then((networkResponse) => {
      if (isCacheableResponse(networkResponse)) {
        return cache
          .put(request, networkResponse.clone())
          .catch(() => {})
          .then(() => networkResponse);
      }
      return networkResponse;
    })
    .catch(() => undefined);

  if (cachedResponse) {
    event.waitUntil(networkPromise);
    return cachedResponse;
  }

  const networkResponse = await networkPromise;
  return networkResponse || createOfflineResponse(false);
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(CORE_SHELL_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter(
              (key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME
            )
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;

  if (request.method !== "GET") {
    return;
  }

  const url = new URL(request.url);
  if (
    (url.protocol !== "http:" && url.protocol !== "https:") ||
    url.origin !== self.location.origin
  ) {
    return;
  }

  if (isDataJsonRequest(url)) {
    event.respondWith(
      networkFirst(request, { fallbackToShell: false, isJson: true })
    );
    return;
  }

  if (isNavigationRequest(request)) {
    event.respondWith(
      networkFirst(request, { fallbackToShell: true, isJson: false })
    );
    return;
  }

  event.respondWith(staleWhileRevalidate(request, event));
});
