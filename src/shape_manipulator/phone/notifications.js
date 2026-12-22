// Set up the worker and fetch the public key before offering the button.
// subscribe() must run directly in the tap, with user activation intact.
async function notifications() {
  sheet.close();
  const panel = el("div", "notifications");
  const status = el("p", "");
  status.role = "status";
  const done = button("secondary", () => sheet.close(), "Done");
  showSheet("Notifications", panel, status, done);
  const id = device.device_id;
  const post = (action, data = {}) => request("push/" + action, {
    body: JSON.stringify(data), headers: { "X-Sm-Device": id },
  });
  if (!navigator.standalone && !matchMedia("(display-mode: standalone)").matches) {
    status.textContent = "In Safari, tap Share → Add to Home Screen. Open sm from its Home Screen icon and sign in there.";
    return;
  }
  if (!navigator.serviceWorker || !window.PushManager || !window.Notification) {
    status.textContent = "Web Push needs iOS 16.4 or later. Update iOS and open sm from the Home Screen.";
    return;
  }

  let manager, applicationServerKey, enabled;
  const denied = "Allow notifications for sm in Settings → Notifications, then return here.";
  function show(text = "") {
    if (!panel.isConnected || device?.device_id !== id) return;
    const scope = device.can_chat
      ? "Get alerts for new work, Chief replies and permission requests across all projects."
      : "Get alerts for new work across all projects. Enable chat access to include Chief replies and permission requests.";
    panel.replaceChildren(el("p", "connection" + (enabled ? " live" : ""), enabled ? "On for this iPhone" : "Off for this iPhone"),
      el("p", "meta", scope + " The Lock Screen shows only the project and kind of alert."));
    if (enabled) {
      if (Notification.permission === "granted") {
        panel.append(button("primary", () => change("test"), "Send test notification"));
      }
      panel.append(button("secondary", () => change("unsubscribe"), "Turn off notifications"));
    } else if (Notification.permission !== "denied") {
      panel.append(button("primary", () => change("subscribe"), "Turn on notifications"));
    }
    status.textContent = Notification.permission === "denied" ? denied : text;
  }

  async function change(action) {
    for (const control of panel.querySelectorAll("button")) control.disabled = true;
    status.textContent = "Working…";
    try {
      if (action === "subscribe") {
        const sub = await manager.subscribe({ userVisibleOnly: true, applicationServerKey });
        await post(action, { endpoint: sub.endpoint, keys: sub.toJSON().keys });
        enabled = true;
        show();
      } else if (action === "unsubscribe") {
        await post(action);
        enabled = false;
        await removeSubscription();
        show();
      } else {
        await post(action);
        show("Test sent. If it doesn’t appear, check Notifications and Focus in Settings.");
      }
    } catch (e) {
      if (e.status === 401) return expired();
      if (e.message === "notifications_off") {
        enabled = false;
        await removeSubscription();
        show("Registration expired. Turn notifications on again.");
      } else if (e.name === "NotAllowedError") show(denied);
      else if (e.message === "invalid_subscription") show("Use the sm Home Screen app on your iPhone with Apple Web Push.");
      else show("Couldn’t confirm this request. Check the connection to the mini and try again.");
    }
  }

  status.textContent = "Checking this iPhone…";
  try {
    const [settings] = await Promise.all([request("push"), navigator.serviceWorker.register("/push.js")]);
    manager = (await navigator.serviceWorker.ready).pushManager;
    const key = settings.public_key.replaceAll("-", "+").replaceAll("_", "/");
    applicationServerKey = Uint8Array.from(atob(key), c => c.charCodeAt(0));
    enabled = settings.enabled;
    if (enabled && (Notification.permission !== "granted" || !await manager.getSubscription())) {
      await post("unsubscribe");
      enabled = false;
    }
    show();
  } catch (e) {
    if (e.status === 401) return expired();
    status.textContent = "Couldn’t check notifications. Reconnect to the mini and try again.";
  }
}

async function removeSubscription() {
  try {
    const registration = await navigator.serviceWorker?.getRegistration();
    const sub = await registration?.pushManager.getSubscription();
    await sub?.unsubscribe();
  } catch { /* The mini already stopped delivery. */ }
}

// Only navigate after a fresh authenticated baseline. A fragment can also
// come from a link, so never accept an arbitrary URL, command or attachment mode.
let notificationTarget;
function readNotification() {
  if (!location.hash.startsWith("#open=")) return;
  try { notificationTarget = JSON.parse(decodeURIComponent(location.hash.slice(6))); }
  catch { notificationTarget = null; }
  history.replaceState(null, "", "/");
}

function openNotification() {
  const target = notificationTarget;
  notificationTarget = null;
  if (!target) return;
  const { screen, project, id } = target;
  filter = projects.has(project) ? project : "";
  const parent = { screen: "inbox" };
  if (filter && typeof id === "string" && ((screen === "packet" && /^pkt_[\w-]{1,128}$/.test(id)) ||
                 (screen === "handin" && /^hin_[\w-]{1,128}$/.test(id)))) {
    navigate(screen, project, id, parent);
  } else if (filter && screen === "chief") {
    navigate("chief", project, null, parent);
    chat.phase = "paused"; // Reconnect without displacing another device.
  } else {
    navigate("inbox", null, null, null);
    if (project && !filter) message = "This project is no longer available.";
  }
}

readNotification();
addEventListener("hashchange", () => { readNotification(); connect(); });
navigator.serviceWorker?.addEventListener("message", event => {
  if (event.data?.type !== "notification") return;
  notificationTarget = event.data.target;
  connect();
});
