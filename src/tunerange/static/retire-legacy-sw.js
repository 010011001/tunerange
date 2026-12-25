// Retire the old karaoke app's root-scoped offline shell.
// Intentionally no fetch handler, caching, storage deletion or forced reload.
// The replacement activates promptly, but users choose when to reload.
self.addEventListener("install", event => {
  event.waitUntil(self.skipWaiting());
});
self.addEventListener("activate", event => {
  event.waitUntil(self.clients.claim());
});
