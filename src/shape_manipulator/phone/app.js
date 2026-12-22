const main = document.querySelector("main");
const header = document.querySelector("header");
const footer = document.querySelector("footer");
const statusLine = document.querySelector("#status");
const sheet = document.querySelector("dialog");
let device, connection, retry, connected = false, offline = false;
const projects = new Map();
let route = { screen: "inbox" }, filter = "";
let message = "", busy = false, signedOut = false;

function signIn(text = "") {
  notificationTarget = null;
  stop();
  leaveChat();
  drafts.clear();
  sheet.replaceChildren();
  signedOut = true;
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
      message = "Sign-out unconfirmed. Reconnect to the mini or revoke this device there.";
      disconnect();
    }
  }
}

function clearDeviceData() {
  try {
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(prefix) || key.startsWith(chatPrefix)) localStorage.removeItem(key);
    }
  } catch { /* Storage unavailable. */ }
}

function expired() {
  // Also discard unfinished requests and drafts on a cold start after revocation.
  clearDeviceData();
  signIn(device ? "Access ended. Pair again to sign in." : "");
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
    statusLine.replaceChildren();
    chat = new ChiefChat(route.project, back);
    return chat.update();
  }
  header.replaceChildren(back || el("strong", "brand", logo(), "Shape Manipulator"),
    el("span", "connection" + (connected ? " live" : ""), connected ? "Live" : "Paused"), user);

  const problems = [...projects.values()].filter(p => p.error);
  const notices = [];
  if (offline) notices.push("Can’t reach the mini. Actions paused.");
  else if (!connected) notices.push("Connecting to the mini…");
  if (problems.length) notices.push("Unavailable · " + problems.map(p => p.project).join(", "));
  if (busy) notices.push("Checking the result…");
  if (message) notices.push(message);
  statusLine.replaceChildren(...notices.map(text => el("p", "", text)));
  if (offline || problems.length) statusLine.append(button("retry", connect, "Retry"));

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
  if (chat) leaveChat();
  message = "";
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
  if (route.detail && route.project === p.project) draw();
  try {
    do {
      p.again = false;
      const seen = route;
      const open = route.project === p.project && ["handin", "packet"].includes(route.screen);
      const [work, detail] = await Promise.all([
        request(projectPath(p.project) + "work"),
        open && request(detailPath()).catch(e => { if (e.status !== 404) throw e; }),
      ]);
      if (live !== connection || projects.get(p.project) !== p) return;
      p.work = work;
      p.error = false;
      if (open && seen === route) {
        const old = route.detail;
        route.missing = !detail;
        const changed = old && (!detail || old.updated_seq !== detail.updated_seq || old.state !== detail.state);
        if (changed) {
          sheet.close();
          if (!busy && detail?.state !== route.expectedState) {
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
    if (route.project === p.project) sheet.close();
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
  if (route.project === name && (reset || info.status !== "ready")) {
    sheet.close();
    if (reset) route.detail = null;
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
  chat?.pause();
  connection?.abort();
  connection = null;
  connected = false;
  sheet.close();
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
    device = { device_id: baseline.device_id, can_write: baseline.can_write, can_chat: baseline.can_chat };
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
          if (device.can_write !== data.can_write || device.can_chat !== data.can_chat) sheet.close();
          device = data;
          connected = true;
          recover();
        }
        if (kind === "changes") for (const change of data) updateProject(change);
        draw();
      });
  } catch (e) {
    if (connection !== live) return;
    if (e.status === 401) expired();
    else disconnect(e.message === "disconnected" ? 100 : 2000);
  }
}

function canAct() {
  const p = projects.get(route.project);
  return device?.can_write && connected && !busy && !p?.loading && !p?.error && !!p?.work && !!route.detail;
}

// Recover an unfinished decision with its exact path and serialized body.
const prefix = "sm.pending.";
function forget(id) {
  try { localStorage.removeItem(prefix + id); } catch { /* Storage unavailable. */ }
}

function submit(body) {
  const suffix = route.screen === "packet" ? "/decision" : "/review";
  const pending = { path: detailPath() + suffix, body: JSON.stringify(body) };
  try {
    // A second tab can be sharing this device. Finish the existing request
    // before accepting another confirmation.
    if (localStorage.getItem(prefix + device.device_id)) return recover();
    localStorage.setItem(prefix + device.device_id, JSON.stringify(pending));
  } catch {
    message = "Can’t save a recovery copy on this phone. Nothing sent.";
    return draw();
  }
  deliver(pending, false);
}

function recover() {
  if (!device.can_write || busy) return;
  let saved;
  try { saved = localStorage.getItem(prefix + device.device_id); } catch { return; }
  if (saved) deliver(JSON.parse(saved), true);
}

async function deliver(pending, replay) {
  const id = device.device_id;
  busy = true;
  message = "";
  draw();
  try {
    const headers = { "X-Sm-Device": id };
    if (replay) headers["X-Sm-Replay"] = "1";
    const result = await request(pending.path, { headers, body: pending.body });
    if (device?.device_id !== id) return;
    forget(id);
    if (route.detail && pending.path.startsWith(detailPath() + "/")) route.expectedState = result.state;
    message = (replay ? "Recovered result · " : "Saved · ") + stateName(result.state);
  } catch (e) {
    if (device?.device_id !== id) return;
    if (e.message === "app_updated") return; // New app will check the same receipt.
    if (e.status === 401) return expired();
    if (!(e instanceof Failure) || e.status >= 500) {
      message = "Reply missing. Checking with the mini before any further changes.";
      return disconnect();
    }
    if (e.message === "write_forbidden") {
      device.can_write = false;
      message = "Write access removed. Check this decision on the mini.";
      return;
    }
    forget(id);
    message = ({
      stale_packet: "Packet changed. Review it again before deciding.",
      handin_reviewed: "This hand-in has already been reviewed.",
      request_not_received: "The mini didn’t receive this action. Review and confirm again.",
      invalid_request: "The mini refused this change. Check the details before trying again.",
      request_too_large: "Text too long. Shorten it and try again.",
    })[e.message] || "Result uncertain. Check the project on the mini before deciding again.";
  } finally {
    busy = false;
    if (device?.device_id === id) {
      if (connected) for (const p of projects.values()) {
        if (pending.path.startsWith(projectPath(p.project))) refresh(p);
      }
      draw();
    }
  }
}

addEventListener("offline", () => { if (!signedOut) disconnect(); });
addEventListener("online", connect);
addEventListener("pagehide", stop);
addEventListener("pageshow", event => { if (event.persisted) connect(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { stop(); draw(); }
  else connect();
});
connect();
