const main = document.querySelector("main");
const header = document.querySelector("header");
const footer = document.querySelector("footer");
const statusLine = document.querySelector("#status");
const sheet = document.querySelector("dialog");
let device, connection, retry, connected = false, offline = false;
const projects = new Map();
let route = { screen: "inbox" }, filter = "";
let message = "", signedOut = false;

function signIn(text = "") {
  notificationTarget = null;
  signedOut = true;
  stop();
  leaveChat();
  for (const item of deliveries.values()) item.detach();
  sheet.close();
  drafts.clear();
  sheet.replaceChildren();
  device = null;
  projects.clear();
  filter = message = "";
  route = { screen: "inbox" };
  header.replaceChildren();
  footer.replaceChildren();
  statusLine.replaceChildren();
  const input = el("input");
  input.type = "password";
  input.autocomplete = "one-time-code";
  input.autocapitalize = "none";
  input.spellcheck = false;
  input.placeholder = "Paste your code";
  const error = el("p", "error", text);
  error.role = "alert";
  const send = el("button", "primary", "Sign in");
  const form = el("form", "login", logo(), el("h1", "", "Shape Manipulator"),
    el("p", "", "On the mini, run the command below. Your code works once and expires in five minutes."),
    el("code", "", "sm client pair iPhone"), el("label", "", "Pairing code", input), send, error,
    el("p", "meta", "For the Home Screen app, add this page to your Home Screen first. Then open the app and sign in."));
  input.required = true;
  form.onsubmit = async event => {
    event.preventDefault();
    if (send.disabled) return;
    send.disabled = true;
    error.textContent = "";
    const body = JSON.stringify({ code: input.value.trim() });
    input.value = "";
    try {
      await request("pair", { body });
      signedOut = false;
      main.replaceChildren(el("p", "", "Loading projects…"));
      connect();
    } catch (e) {
      error.textContent = e.message === "invalid_code" ? "Invalid or expired code. Get a new code on the mini." :
        e.status === 403 ? "Use the private HTTPS address in Safari or the Home Screen app." :
        "Couldn’t confirm sign-in. Check the mini and sm client devices before pairing again.";
      send.disabled = false;
    }
  };
  main.replaceChildren(form);
}

async function signOut() {
  sheet.close();
  const id = device.device_id;
  signedOut = true;
  stop();
  draw();
  try {
    await request("sign-out", { body: "{}", headers: { "X-Sm-Device": id } });
    removeSubscription();
    clearDeviceData();
    signIn("Signed out.");
  } catch (e) {
    if (e.status === 401) expired();
    else if (device) {
      signedOut = false;
      message = "Sign-out unconfirmed. Reconnect to the mini or revoke this device there.";
      disconnect();
    }
  }
}

function clearDeviceData() {
  let removed = false;
  try {
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(prefix) || key.startsWith(chatPrefix)) {
        localStorage.removeItem(key);
        removed = true;
      }
    }
  } catch { /* Storage unavailable. */ }
  return removed;
}

function expired() {
  // Also discard unfinished requests and drafts on a cold start after revocation.
  const removed = clearDeviceData();
  signIn(device || removed ? "Access ended. Pair again to sign in." : "");
}

// A refresh between touch-down and click must leave Cancel in the DOM.
function clearStatus() {
  for (const node of statusLine.querySelectorAll(":scope > :not(.restored)")) node.remove();
}

function drawStatus() {
  const problems = [...projects.values()].filter(p => p.error);
  const notices = [];
  if (offline) notices.push(el("p", "", "Can’t reach the mini."));
  else if (!connected) notices.push(el("p", "", "Connecting to the mini…"));
  if (problems.length) notices.push(el("p", "", "Unavailable · " + problems.map(p => p.project).join(", ")));
  if (offline || problems.length) notices[0].append(button("retry", connect, "Retry"));
  if (message) notices.push(el("p", "", message));
  clearStatus();
  statusLine.append(...notices);
  for (const item of deliveries.values()) {
    if (!item.warning) statusLine.append(item.notice());
  }
}

function draw() {
  if (!device) return;
  if (chat) return chat.update();
  const p = projects.get(route.project);
  const items = [...projects.values()].flatMap(p => waiting(p.project, p.work))
    .sort((a, b) => a.rank - b.rank || b.ts.localeCompare(a.ts) || b.seq - a.seq || a.project.localeCompare(b.project));
  const item = items.find(n => n.project === route.project &&
    (route.screen === "notice" ? n.seq === route.id : n.packet_id === route.id));
  const user = button("account", account, icon("person"));
  user.setAttribute("aria-label", "Device and sign out");
  const back = route.parent && button("back", () => {
    const { screen, project, id, parent, scroll } = route.parent;
    navigate(screen, project, id, parent, scroll);
  }, icon("back"), route.parent.screen === "inbox" ? "Needs you" : route.parent.screen === "projects" ? "Projects" : "Back");
  if (route.screen === "chief") {
    clearStatus();
    chat = chiefFor(route.project);
    chat.show(back);
    return chat.update();
  }
  header.replaceChildren(back || el("strong", "brand", logo(), "Shape Manipulator"),
    el("span", "connection" + (connected ? " live" : ""), connected ? "Live" : "Paused"), user);

  drawStatus();

  let page, controls = [];
  const detail = route.detail;
  if (route.screen === "inbox" || route.screen === "projects") {
    page = route.screen === "inbox" ? inbox(items) : projectList();
    for (const [screen, label] of [["inbox", "Inbox"], ["projects", "Projects"]]) {
      const tab = button("tab", () => navigate(screen, null, null, null), icon(screen), label);
      if (screen === "inbox" && items.length) tab.append(el("span", "count", items.length));
      if (route.screen === screen) tab.setAttribute("aria-current", "page");
      controls.push(tab);
    }
  } else if (route.screen === "project") page = packetList(p);
  else if (route.screen === "notice") {
    page = item ? el("section", "detail", el("p", "meta", item.project, " · ", item.line),
      el("h1", "", item.title || item.line), item.type === "question" && discuss("Shaper question " + item.reference),
      el("p", "plain", item.detail), elsewhere()) :
      el("p", "", "This is no longer waiting.");
  } else if (route.missing || !p) page = el("p", "", "This item is no longer available.");
  else if (!detail) page = el("p", "", "Waiting for current data…");
  else if (route.screen === "packet") {
    page = packetPage(detail, item);
    controls = actionBar(detail.actions);
  } else {
    page = handinPage(detail);
    if (detail.state === "pending") controls = actionBar(["accept", "dismiss"]);
  }
  main.replaceChildren(page);
  footer.replaceChildren(...controls);
}

function navigate(screen, project, id, parent = { ...route, detail: null, scroll: scrollY }, scroll = 0) {
  sheet.close();
  if (chat) leaveChat();
  else message = "";
  route = { screen, project, id, parent };
  draw();
  scrollTo(0, scroll);
  if (connection && ["packet", "handin"].includes(screen)) refresh(projects.get(project));
}

function openItem(item) {
  if (item.packet_id) navigate("packet", item.project, item.packet_id);
  else if (item.can_review) navigate("handin", item.project, item.reference);
  else navigate("notice", item.project, item.seq);
}

function projectPath(project) {
  return "projects/" + encodeURIComponent(project) + "/";
}

function detailPath() {
  return projectPath(route.project) + route.screen + "s/" + encodeURIComponent(route.id);
}

// Coalesce a burst, including changes that arrive during a read. Older reads
// never replace a new project history, page or connection.
async function refresh(p) {
  if (!p || !connection || p.status !== "ready") return;
  if (p.loading) { p.again = true; return; }
  const live = connection;
  p.loading = true;
  try {
    do {
      p.again = false;
      const seen = route;
      const open = route.project === p.project && ["handin", "packet"].includes(route.screen);
      const [work, detail] = await Promise.all([
        request(projectPath(p.project) + "work"),
        open && request(detailPath(), { headers: { "X-Sm-History": "1" } }).catch(e => { if (e.status !== 404) throw e; }),
      ]);
      if (live !== connection || projects.get(p.project) !== p) return;
      p.work = work;
      p.error = false;
      if (open && seen === route) {
        const old = route.detail;
        route.missing = !detail;
        const changed = old && (!detail || old.history_id !== detail.history_id ||
          old.updated_seq !== detail.updated_seq || old.state !== detail.state);
        if (changed) {
          sheet.close();
          if (!deliveries.has(decisionPath()) && detail?.state !== route.expectedState) {
            if (old.actions?.length && detail?.actions.length) {
              message = "Packet changed. Review it again before deciding.";
            } else if (old.state === "pending") {
              message = "Hand-in changed.";
            }
          }
          route.expectedState = null;
        }
        // Related state (e.g. a waiting parent) can change at the same
        // packet sequence. Keep an unchanged review bound to its own snapshot.
        if (!sheet.open || !old) route.detail = detail;
      }
    } while (p.again);
  } catch (e) {
    if (live !== connection || projects.get(p.project) !== p) return;
    if (e.status === 401) return expired();
    if (!(e instanceof Failure)) return disconnect();
    p.error = true;
    setTimeout(() => {
      if (live === connection && projects.get(p.project) === p && p.error) refresh(p);
    }, 4000);
  } finally {
    p.loading = false;
    if (live === connection) draw();
  }
}

function updateProject(info) {
  const name = info.project, old = projects.get(name);
  const reset = !old || info.reset || info.history_id !== old.history_id || info.status === "removed";
  if (route.project === name && reset) {
    sheet.close();
    route.detail = null;
  }
  if (info.status === "removed") {
    projects.delete(name);
    if (filter === name) filter = "";
    return;
  }
  // Share a pending read only within the same healthy connection and history.
  const reuse = !reset && old.live === connection && info.status === "ready" && old.status === "ready";
  const p = reuse ? old : { ...info, live: connection, work: reset ? null : old.work, error: info.status !== "ready" };
  projects.set(name, p);
  refresh(p);
}

function stop() {
  clearTimeout(retry);
  if (chat) sheet.close();
  for (const view of chiefs.values()) view.pause();
  connection?.abort();
  connection = null;
  connected = false;
  checkDeliveries();
}

function disconnect(delay = 2000) {
  stop();
  offline = true;
  if (device) draw();
  else if (!signedOut) main.replaceChildren(el("p", "", "Can’t reach the mini."), button("secondary", connect, "Retry"));
  retry = setTimeout(connect, delay);
}

async function connect() {
  if (document.hidden || signedOut) return;
  stop();
  const live = connection = new AbortController();
  draw();
  try {
    const baseline = await request("projects");
    if (connection !== live) return;
    if (device && device.device_id !== baseline.device_id) return location.reload();
    if (device?.can_write && !baseline.can_write || chat && !baseline.can_chat) sheet.close();
    const firstLoad = !device;
    device = { device_id: baseline.device_id, can_write: baseline.can_write, can_chat: baseline.can_chat };
    restoreDeliveries(firstLoad);
    checkDeliveries();
    offline = false;
    const names = new Set(baseline.projects.map(p => p.project));
    for (const project of projects.keys()) if (!names.has(project)) updateProject({ project, status: "removed" });
    for (const p of baseline.projects) updateProject(p);
    openNotification();
    draw();
    await streamEvents("updates", { signal: live.signal, headers: { "Last-Event-ID": baseline.cursor } },
      (kind, data) => {
        if (connection !== live) return;
        if (kind === "reload") return connect();
        if (kind === "access") {
          if (data.device_id !== device.device_id) return location.reload();
          if (device.can_write && !data.can_write || chat && !data.can_chat) sheet.close();
          device = data;
          connected = true;
          for (const view of chiefs.values()) view.update();
          checkDeliveries();
        }
        if (kind === "changes") {
          for (const change of data) updateProject(change);
          checkDeliveries();
        }
        draw();
      });
  } catch (e) {
    if (connection !== live) return;
    if (e.status === 401) expired();
    else disconnect(e.message === "disconnected" ? 100 : 2000);
  }
}

function canAct() {
  return device?.can_write && !signedOut && !!route.detail?.history_id && !deliveries.has(decisionPath());
}

addEventListener("offline", () => { if (!signedOut) disconnect(); });
addEventListener("online", connect);
function hidePage() {
  stop();
  for (const item of deliveries.values()) item.pauseWarning();
}

addEventListener("pagehide", hidePage);
addEventListener("pageshow", event => { if (event.persisted) connect(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { hidePage(); draw(); }
  else connect();
});
connect();
