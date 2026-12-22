// Safari requires a visible notification for every push, even with a window open.
self.addEventListener("push", event => {
  let note;
  try { note = event.data.json(); } catch { /* Still present a generic alert. */ }
  event.waitUntil(self.registration.showNotification(note?.title || "sm: Needs you", {
    tag: note?.tag, data: note?.open || {}, icon: "/icon.png",
  }));
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const target = event.notification.data || {};
  event.waitUntil((async () => {
    const windows = await clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const page of windows) {
      const url = new URL(page.url);
      if (url.origin !== self.location.origin || url.pathname !== "/") continue;
      try {
        await page.focus();
        page.postMessage({ type: "notification", target });
        return;
      } catch { /* A closing window may disappear before focus. */ }
    }
    const url = new URL("/", self.location.origin);
    url.hash = "open=" + encodeURIComponent(JSON.stringify(target));
    await clients.openWindow(url.href);
  })());
});
