// Minimal service worker: it makes the hub installable as an app (own window, taskbar icon,
// start at sign-in). Nothing is cached: the hub is always live data from the laptop.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {}); // network as usual
