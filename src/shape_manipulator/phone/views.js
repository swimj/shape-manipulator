// Project text is always a text node. Only these fixed paths and the static
// page template supply markup.
const icons = {
  inbox: "M3 14l4-10h10l4 10v6H3z M3 14h5l2 3h4l2-3h5",
  projects: "M3 5h7l2 3h9v12H3z M3 10h18",
  person: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M15 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0 M6 18q6-7 12 0",
  back: "M15 5l-7 7 7 7",
  next: "M9 6l6 6-6 6",
  down: "M6 9l6 6 6-6",
  packet: "M12 2l9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10 M7.5 4.5l9 5",
  handin: "M5 3h10l4 4v14H5z M14 3v5h5 M9 12h6 M9 16h4",
  question: "M4 18V6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 3z M10 9a2 2 0 1 1 3 1.7L12 12 M12 15v-.2",
  stuck: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v6 M12 16v.1",
  check: "M5 13l4 4L19 7",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v5l3 2",
  chat: "M3 5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H9l-6 4z M8 8h8 M8 12h5",
  clip: "M20 11l-8 8a5.5 5.5 0 0 1-8-8l8-8a4 4 0 0 1 6 6l-8 8a2 2 0 0 1-3-3l8-8",
  send: "M12 20V4 M5 11l7-7 7 7",
  close: "M6 6l12 12 M6 18L18 6",
  more: "M5 12h.1m6.9 0h.1m6.9 0h.1",
  stop: "M5 5h14v14H5z",
  terminal: "M4 6l6 6-6 6 M12 18h8",
};

function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", icons[name]);
  svg.append(path);
  return svg;
}

function el(tag, cls, ...content) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  node.append(...content.filter(c => c != null && c !== false));
  return node;
}

function button(cls, click, ...content) {
  const node = el("button", cls, ...content);
  node.type = "button";
  node.onclick = click;
  return node;
}

function logo() {
  const image = el("img", "logo");
  image.src = "/icon.png";
  image.alt = "";
  return image;
}

const tags = new Set("p span h1 h2 h3 h4 h5 h6 ul ol li strong em s code pre blockquote a br hr table thead tbody th tr td".split(" "));
function prose(tokens) {
  function node(token) {
    if (typeof token === "string") return document.createTextNode(token);
    const [tag, ...children] = token;
    const element = el(tags.has(tag) ? tag : "span");
    if (tag === "a") {
      const href = children.shift();
      if (/^https?:\/\//i.test(href)) {
        element.href = href;
        element.target = "_blank";
        element.rel = "noopener noreferrer nofollow";
      }
    }
    if (tag === "ol") element.start = children.shift();
    element.append(...children.map(node));
    if (tag === "li") {
      const text = element.querySelector(":scope > p:first-child > span")?.firstChild;
      const mark = text?.nodeType === Node.TEXT_NODE && text.data.match(/^\[([ xX])\]\s+/);
      if (mark) {
        const box = el("input");
        box.type = "checkbox";
        box.disabled = true;
        box.checked = mark[1] !== " ";
        text.deleteData(0, mark[0].length);
        text.before(box);
        element.className = "task";
      }
    }
    return element;
  }
  return el("article", "prose", ...tokens.map(node));
}

const decisions = ["packet_proposed", "packet_reproposed_after_go", "packet_flagged"];
const problems = {
  reply: "Couldn’t pass on your answer", parent: "Parent packet closed",
  restack: "PR restack needs you", checks: "PR checks need you", stop: "Run blocked",
};

// Match NoticeArchive.items and InboxItem.Rank in macos/Inbox.swift.
function waiting(project, work) {
  if (!work) return [];
  const issues = work.attention.map(p => ({
    ...p, seq: 0, ts: "", line: problems[p.kind] || problems.stop, kind: "work_problem",
  }));
  const rows = work.needs_you.filter(n => n.kind !== "run_blocked" ||
    !issues.some(p => p.packet_id === n.packet_id));
  const items = [], seen = new Map();
  for (const row of rows.concat(issues).sort((a, b) => b.seq - a.seq)) {
    const existing = seen.get(row.packet_id);
    if (existing) {
      existing.line += " · " + row.line;
      existing.problem = true;
      continue;
    }
    const type = decisions.includes(row.kind) ? "packet" :
      row.kind === "handin_received" ? "handin" :
      row.kind === "tension_opened" ? "question" : row.kind === "sync_due" ? "clock" : "stuck";
    const old = type === "question" && Date.now() - Date.parse(row.ts) >= 7 * 86400000;
    const item = { ...row, project, type, rank: type === "stuck" ? 0 : old ? 2 : 1 };
    if (row.packet_id) seen.set(row.packet_id, item);
    items.push(item);
  }
  return items;
}

function age(ts) {
  const minutes = Math.floor((Date.now() - Date.parse(ts)) / 60000);
  if (!ts || !Number.isFinite(minutes)) return "";
  if (minutes < 1) return "Now";
  if (minutes < 60) return minutes + "m";
  if (minutes < 1440) return Math.floor(minutes / 60) + "h";
  return Math.floor(minutes / 1440) + "d";
}

function row(type, click, label, title, meta, time) {
  return button("row " + type, click,
    el("span", "symbol", icon(type)),
    el("span", "copy", el("span", "eyebrow", label), el("strong", "", title),
      meta && el("span", "meta", meta)),
    el("span", "trail", time && el("span", "", time), icon("next")));
}

function inbox(items) {
  const select = el("select");
  select.setAttribute("aria-label", "Filter by project");
  select.add(new Option("All projects", ""));
  for (const name of projects.keys()) select.add(new Option(name, name));
  select.value = filter;
  select.onchange = () => { filter = select.value; draw(); };
  const picker = el("label", "picker", filter || "All projects", icon("down"), select);
  const rows = items.filter(n => !filter || n.project === filter);
  const result = el("section", "", el("div", "heading", el("h1", "", "Needs you"), picker));
  const groups = ["Stuck", "Decisions & reviews", "Older questions"];
  for (const [rank, heading] of groups.entries()) {
    const group = rows.filter(n => n.rank === rank);
    if (!group.length) continue;
    result.append(el("h2", "group", heading, el("span", "", group.length)),
      el("div", "list", ...group.map(item => row(item.type, () => openItem(item),
        item.line, item.title || item.line, [item.project, item.handle].filter(Boolean).join("  ·  "), age(item.ts)))));
  }
  if (!rows.length) {
    const complete = connected && [...projects.values()].every(p => p.work && !p.error && !p.loading);
    result.append(el("div", "empty", complete ? icon("check") : icon("clock"),
      el("h2", "", complete ? "Nothing waiting" : "Checking for work…"),
      complete ? filter || "Across all projects" : "Waiting for current project data."));
  }
  return result;
}

function projectList() {
  const list = el("div", "list");
  for (const p of projects.values()) {
    const count = p.work?.packets.length;
    const description = p.error ? "Unavailable" : !p.work ? "Loading…" :
      count + (count === 1 ? " packet" : " packets") + " · " + waiting(p.project, p.work).length + " waiting";
    list.append(row("projects", () => navigate("project", p.project), null, p.project, description));
  }
  return el("section", "", el("h1", "", "Projects"), list.childElementCount ? list : "No projects yet.");
}

function stateName(state) {
  return ({ pr_open: "PR open", discuss: "In discussion", merge_blocked: "Merge blocked" })[state] ||
    state[0].toUpperCase() + state.slice(1);
}

function packetList(p) {
  const packets = p?.work?.packets;
  return el("section", "", el("h1", "", route.project),
    p && el("div", "list", row("chat", () => navigate("chief", p.project), null, "Chief",
      device.can_chat ? "Open conversation" : "How to enable chat")),
    el("h2", "group", "Current packets", packets && el("span", "", packets.length)),
    packets?.length ? el("div", "list", ...packets.map(packet => row("packet",
      () => navigate("packet", p.project, packet.id), stateName(packet.state), packet.title,
      [packet.handle, packet.size, packet.waiting_on && "Waiting on " + packet.waiting_on].filter(Boolean).join("  ·  ")))) :
      !p ? "Project removed." : packets ? "No current packets." : "Waiting for project data.");
}

const elsewhere = () => el("p", "hint", "Continue with Chief or on the Mac.");
function packetPage(packet, item) {
  const page = el("section", "detail",
    el("p", "meta", [route.project, packet.handle, packet.size, packet.execution === "attached" ? "Attached" : "Hand-off",
      packet.model, packet.reasoning_effort && packet.reasoning_effort + " effort", packet.guide_warning].filter(Boolean).join("  ·  ")),
    el("h1", "", packet.title), el("div", "detail-actions", el("span", "state", stateName(packet.state)),
      discuss("Packet " + packet.handle + " (" + packet.id + ")")));
  const problem = item && (item.type !== "packet" || item.problem);
  if (problem) page.append(el("h2", "", item.line));
  if (packet.shelved_at) page.append(el("p", "plain", "Shelved ", new Date(packet.shelved_at).toLocaleString(),
    " · ", packet.shelve_reason));
  if (packet.waiting_on) page.append(el("p", "", "Waiting on packet ", packet.waiting_on,
    packet.parent_state === "shelved" && " · parent shelved",
    packet.dependency_issue && " · " + stateName(packet.dependency_issue)));
  if (packet.state === "blocked" && !packet.question && packet.stop_reason) {
    page.append(el("p", "", packet.stop_reason.replaceAll("_", " ")));
  }
  const texts = new Set([packet.replacement_note, packet.question, packet.reply_issue, packet.feedback_question, packet.feedback_reply,
    packet.check_issue, packet.check_reply, packet.failure, packet.restack_note, packet.review_note, packet.decision_note]);
  for (const text of texts) if (text) page.append(el("p", "plain", text));
  if (problem || (item && !packet.actions.length)) page.append(elsewhere());
  page.append(el("hr"), prose(packet.body_md));
  if (packet.rationale.length) page.append(el("hr"), el("h2", "", "Rationale"), prose(packet.rationale));
  return page;
}

function handinPage(detail) {
  const page = el("section", "detail",
    el("p", "meta", route.project, "  ·  Hand-in"), el("h1", "", detail.summary),
    el("div", "detail-actions", el("span", "state", stateName(detail.state)), discuss("Hand-in " + route.id)),
    el("p", "meta", detail.source),
    el("hr"), prose(detail.body));
  if (detail.labels.length) page.append(el("p", "meta", detail.labels.join(" · ")));
  if (detail.refs.length) page.append(el("h2", "", "References"),
    el("ul", "", ...detail.refs.map(ref => el("li", "", ref))));
  if (detail.attachments.length) {
    page.append(el("h2", "", "Files on the mini"), ...detail.attachments.map(file =>
      el("p", "meta", file.name, " · ", file.type, " · ", file.size, " bytes")));
  }
  const source = detail.source_packet;
  if (source) page.append(el("h2", "", "Source packet"), el("div", "list",
    row("packet", () => navigate("packet", route.project, source.id), source.handle, source.title)));
  return page;
}

const actions = {
  go: ["Go", "Approve this packet. Agents can start running code on the mini."],
  "no-go": ["No-go", "Reject this packet. Its work can return to intake for shaping."],
  defer: ["Defer", "Park this packet with its brief intact. It won’t run while deferred."],
  undefer: ["Bring back", "Return this packet to proposed for a decision. It won’t start yet."],
  accept: ["Accept", "Add this hand-in to intake for shaping."],
  dismiss: ["Dismiss", "Close this hand-in without adding it to intake."],
};

function actionBar(list) {
  if (!list.length) return [];
  if (!device.can_write) return [button("readonly", account,
    device.can_chat ? "How to enable decisions and reviews" : "Read-only · How to enable changes", icon("next"))];
  return list.map(action => {
    const style = ["go", "accept", "undefer"].includes(action) ? "primary" :
      ["no-go", "dismiss"].includes(action) ? "destructive" : "secondary";
    const node = button(style, () => confirmAction(action), actions[action][0]);
    node.disabled = !canAct();
    return node;
  });
}

function showSheet(title, ...content) {
  const heading = el("h2", "", title);
  heading.id = "dialog-title";
  sheet.replaceChildren(heading, ...content.filter(c => c != null));
  sheet.showModal();
}

function account() {
  const grant = device.can_write ? el("p", "", "You can review hand-ins and decide on packets.") :
    el("div", "", el("p", "", device.can_chat ? "" : "Read-only. ",
      "To allow decisions and reviews across all projects, run this on the mini."),
      el("code", "", "sm client grant-write " + device.device_id),
      el("p", "", "Go can start agents that run code on the mini."));
  showSheet("This device", el("p", "meta", device.device_id), grant,
    device.can_chat ? el("p", "", "Chief chat enabled across all projects.") : chatAccess(),
    button("secondary", notifications, "Notifications"),
    button("destructive", signOut, "Sign out"), button("secondary", () => sheet.close(), "Done"));
}

function confirmAction(action) {
  if (!canAct()) return;
  const { project, detail } = route;
  const [label, effect] = actions[action];
  const field = ({ defer: "note", "no-go": "note", accept: "summary", dismiss: "reason" })[action];
  const input = el("textarea");
  input.autocomplete = "off";
  if (field === "summary") input.value = detail.summary;
  const send = button(["dismiss", "no-go"].includes(action) ? "destructive" : "primary", () => {
    if (!canAct() || !sheet.open || route.detail !== detail) return;
    const value = input.value.trim();
    const body = { request_id: crypto.randomUUID(), confirmed: true, action };
    if (detail.handle) body.seen_through = detail.through_seq;
    if (field && value && (field !== "summary" || value !== detail.summary)) body[field] = value;
    sheet.close();
    submit(body);
  }, "Confirm " + label);
  if (field === "reason") {
    send.disabled = true;
    input.oninput = () => { send.disabled = !input.value.trim(); };
  }
  const labels = { note: "Note (optional)", reason: "Reason (required)", summary: "Intake summary (optional edit)" };
  showSheet(label + "?", el("p", "meta", [project, detail.handle,
    action === "go" && detail.reasoning_effort && detail.reasoning_effort + " effort"].filter(Boolean).join("  ·  ")),
    el("strong", "", detail.title || detail.summary), el("p", "", effect),
    field && el("label", "", labels[field], input), send, button("secondary", () => sheet.close(), "Cancel"));
}
