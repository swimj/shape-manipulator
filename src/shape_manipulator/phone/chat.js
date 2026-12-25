const chatPrefix = "sm.chat.";
const drafts = new Map();
const chiefs = new Map();
const MiB = 1024 * 1024;
let chat;

function draftFor(project) {
  if (!drafts.has(project)) drafts.set(project, new ChatDraft(project));
  return drafts.get(project);
}

function chiefFor(project) {
  if (!chiefs.has(project)) chiefs.set(project, new ChiefChat(project));
  return chiefs.get(project);
}

function chatAccess() {
  return el("div", "grant", el("p", "", "To allow Chief chat across all projects, run this on the mini."),
    el("code", "", "sm client grant-chat " + device.device_id),
    el("p", "", "Chief can run commands on the mini, even without direct write access."));
}

function discuss(reference) {
  return button("discuss", () => {
    navigate("chief", route.project);
    chat.addReference(reference);
  }, icon("chat"), "Discuss with Chief");
}

function leaveChat() {
  if (chat && (signedOut || !chat.delivery?.value.waiting || chat.delivery.overdue)) chat.close();
  chat = null;
  main.onpointerdown = footer.onpointerdown = null;
  document.body.classList.remove("talking");
}

function chatViewport() {
  if (!chat) return;
  const viewport = window.visualViewport;
  document.body.style.setProperty("--chat-height", (viewport?.height || innerHeight) + "px");
  document.body.style.setProperty("--chat-top", (viewport?.offsetTop || 0) + "px");
  if (chat.log.follow) chat.log.bottom();
}

window.visualViewport?.addEventListener("resize", chatViewport);
window.visualViewport?.addEventListener("scroll", chatViewport);

// One record per device and project. Files live only in this page.
// Keep the confirmed outcome and the draft in step even after navigation.
class ChatDraft {
  constructor(project) {
    this.project = project;
    this.device = device.device_id;
    this.key = chatPrefix + this.device + "." + project;
    this.files = [];
    this.text = this.error = "";
    try {
      const saved = JSON.parse(localStorage.getItem(this.key));
      if (saved) {
        this.pending = saved.pending;
        this.text = saved.text ?? JSON.parse(this.pending.body).text;
        this.unknown = saved.unknown;
        this.missing = saved.files;
      }
    } catch { this.error = "Couldn’t restore the draft on this phone."; }
  }

  save() {
    const files = this.files.length > 0 || this.missing;
    // A reload cannot reconstruct an exact binary request. Keep its text
    // and mark the outcome uncertain instead of retrying without the files.
    const upload = this.pending?.upload;
    const unknown = upload ? "upload" : this.unknown;
    const pending = upload ? null : this.pending;
    // The serialized message already holds the draft until delivery.
    const text = pending?.action === "message" && JSON.parse(pending.body).text === this.text ? undefined : this.text;
    try {
      if (this.text.length > MiB) throw new Error("Draft exceeds the message limit");
      if (!this.text && !files && !unknown && !pending) localStorage.removeItem(this.key);
      else localStorage.setItem(this.key, JSON.stringify({ text, files, unknown, pending }));
      return true;
    } catch {
      this.error = "Can’t save this draft on the phone. Keep the page open.";
      return false;
    }
  }

  attach(files) {
    const batch = this.files.concat(files);
    const large = files.find(f => f.size > 10 * MiB);
    if (large) this.error = large.name + " is too large. Choose files up to 10 MiB each.";
    else if (batch.length > 10) this.error = "Attach up to 10 photos or files.";
    else if (batch.reduce((sum, f) => sum + f.size, 0) > 20 * MiB) this.error = "Choose up to 20 MiB in total.";
    else {
      this.error = "";
      this.missing = false;
      this.files = batch;
      this.save();
    }
  }

  submit(action, data) {
    const upload = action === "message" && this.files.length > 0;
    if (upload) data.files = this.files.map(({ name, size }) => ({ name, size }));
    const body = JSON.stringify({ ...data, request_id: crypto.randomUUID() });
    if (new Blob([body]).size >= MiB - 4096) {
      this.error = "Message too long. Shorten it and send again.";
      return chat.render();
    }
    this.error = "";
    if (action === "message" && !upload) {
      return queueDelivery({ screen: "chief", project: this.project, path: messagePath(this.project),
        body, stream: chat.log.stream, session: chat.session, deadline: Date.now() + deliveryWindow });
    }
    this.pending = { action, body, upload };
    if (!this.save()) {
      this.pending = null;
      this.error = "Can’t save a recovery copy on this phone. Nothing sent.";
      return chat.render();
    }
    this.deliver(false);
  }

  async deliver(replay) {
    if (this.sending || !this.pending || !connected || !device?.can_chat) return;
    const { action, body, upload } = this.pending;
    const data = JSON.parse(body);
    const headers = { "X-Sm-Device": this.device };
    if (replay) headers["X-Sm-Replay"] = "1";
    if (upload) headers["Content-Type"] = "application/octet-stream";
    this.sending = true;
    chat?.render();
    const current = () => device?.device_id === this.device && drafts.get(this.project) === this;
    try {
      const result = await request(projectPath(this.project) + "chat/" + action, {
        headers, body: upload ? new Blob([body, "\n", ...this.files]) : body,
        signal: AbortSignal.timeout(upload ? 80000 : 20000),
      });
      if (!current()) return;
      if (!result.delivered) throw new Failure(409, "delivery_unknown");
      this.error = "";
      if (action === "message") {
        if (this.text === data.text) this.text = "";
        this.files = [];
      }
      if (chat?.draft === this && chat.log.stream === data.stream) {
        if (action === "permission") chat.permissions.delete(data.id);
        if (action === "stop") chat.stopping();
      }
    } catch (e) {
      if (!current() || e.message === "app_updated") return;
      if (e.status === 401) return expired();
      if (!(e instanceof Failure) || e.status >= 500) {
        if (!replay || !connected) {
          this.sending = false;
          this.error = upload ? "Upload interrupted. Checking delivery…" : "Reply missing. Checking delivery…";
          if (connected) disconnect();
          return;
        }
      }
      const refused = {
        request_not_received: upload ? "Upload interrupted. Nothing sent." : "The mini didn’t receive this request.",
        lease_lost: "Control changed. Nothing sent.",
        permission_gone: "This request was already answered.",
        busy: "Chief is still working. Wait or interrupt the turn.",
        not_ready: "Chief isn’t ready yet.",
        invalid_attachments: "Chief couldn’t open these files. Check them and try again.",
        invalid_upload: "Incomplete upload. Check the files and try again.",
        upload_busy: "Another upload is in progress. Try again shortly.",
        request_too_large: "Message or attachment too large.",
        invalid_request: "Check the message, file names and sizes.",
      };
      this.error = "";
      const reason = replay && (e.status === 429 || e.status === 400) ? null : refused[e.message];
      if (reason) this.error = reason;
      else this.unknown = upload ? "upload" : action;
      if (chat?.draft === this) {
        if (e.message === "permission_gone") chat.permissions.delete(data.id);
        if (e.message === "lease_lost" && data.lease === chat.lease) chat.lost();
        if (e.message === "chat_forbidden") chat.forbidden();
      }
    }
    if (!current()) return;
    this.sending = false;
    this.pending = null;
    this.save();
    if (chat?.draft === this) chat.syncDraft();
  }
}

// A waiting message can reconnect while the app shows another page. Share
// that attachment with the view. Only explicit navigation can use follow.
class ChiefChat {
  constructor(project) {
    this.project = project;
    this.path = projectPath(project) + "chat";
    this.headers = { "X-Sm-Device": device.device_id };
    this.draft = draftFor(project);
    this.permissions = new Map();
    this.log = new Transcript(() => this.history());
    this.phase = "paused";
    this.problem = "";
  }

  get delivery() {
    return deliveries.get(messagePath(this.project));
  }

  show(back) {
    if (!this.delivery && !this.connection) this.phase = "opening";
    const more = button("more", () => this.menu(), icon("more"));
    more.setAttribute("aria-label", "Chat options");
    back.replaceChildren(icon("back"), "Back");
    header.replaceChildren(back, el("div", "chat-title", el("h1", "", "Chief"), el("span", "meta", this.project)), more);
    this.card = el("section", "chat-card");
    this.tray = el("div", "tray");
    this.tray.setAttribute("aria-live", "polite");
    this.composer = this.compose();
    main.replaceChildren(this.log.scroller, this.log.latest, this.card);
    footer.replaceChildren(this.tray, this.composer);
    document.body.classList.add("talking");
    main.onpointerdown = footer.onpointerdown = () => this.activity();
    this.log.paint();
    this.syncDraft();
  }

  close() {
    this.pause();
    chiefs.delete(this.project);
  }

  get ready() {
    return this.phase === "live" && connected && !!this.lease && !this.draft.pending && !this.draft.unknown;
  }

  update() {
    if (!device.can_chat || !projects.has(this.project)) {
      this.pause();
      this.log.reset();
      this.phase = "unavailable";
    } else if (connected && !this.connection && !this.retry && !["elsewhere", "failed"].includes(this.phase)) {
      this.open(this.phase === "opening" ? "follow" : "reconnect");
    }
    if (this === chat) this.draft.deliver(true);
    this.render();
    chatViewport();
  }

  pause() {
    clearTimeout(this.retry);
    this.retry = null;
    this.connection?.abort();
    this.connection = this.lease = null;
    this.permissions.clear();
    this.caught = this.loading = false;
    this.log.older.disabled = false;
    if (this.phase !== "elsewhere") this.phase = "paused";
  }

  forbidden() {
    device.can_chat = false;
    if (this === chat) sheet.close();
    for (const view of chiefs.values()) view.update();
  }

  lost(owner) {
    this.pause();
    if (this === chat) sheet.close();
    this.phase = "elsewhere";
    this.owner = owner;
    this.render();
  }

  stopping() {
    if (!this.lease) return;
    this.phase = "stopping";
    this.retry = setTimeout(() => this.open("reconnect"), 5000);
  }

  reconnectLater({ drain = false } = {}) {
    if (drain) {
      // A failed command can race the stream's taken_over or ended frame.
      // Disable commands but let that frame settle ownership and continuity.
      this.lease = null;
      clearTimeout(this.retry);
    } else this.pause();
    this.phase = "reconnecting";
    this.retry = setTimeout(() => this.open("reconnect"), 1500);
    this.render();
  }

  async open(mode) {
    if (chiefs.get(this.project) !== this || !connected || !device.can_chat) return;
    this.pause();
    this.recent = mode !== "reconnect";
    this.phase = mode === "reconnect" ? "reconnecting" : "connecting";
    this.problem = "";
    const live = this.connection = new AbortController();
    this.render();
    try {
      if (mode === "follow" || mode === "reconnect") {
        const status = await request(this.path);
        if (this.connection !== live) return;
        this.status = status;
        if (!status.running) {
          if (status.restarting) return this.reconnectLater();
          this.problem = status.text || "";
          this.phase = "stopped";
          this.render();
          return;
        }
      }
      const data = { mode };
      if (mode !== "start") data.stream = this.status.stream;
      if (mode === "resume") data.session = this.status.session;
      else if (data.stream && data.stream === this.log.stream) data.after = this.log.seq;
      await streamEvents(this.path + "/attach", {
        headers: this.headers, body: JSON.stringify(data), signal: live.signal, openTimeout: 25000,
      }, (kind, frame) => {
        if (live === this.connection) this.receive(kind, frame);
      });
    } catch (e) {
      if (this.connection !== live) return;
      if (e.status === 401) return expired();
      if (e.message === "chat_forbidden") return this.forbidden();
      if (e.message === "occupied") return this.lost(this.status.owner);
      if (e.message === "invalid_cursor") this.log.reset();
      if (e.message === "host_unavailable" || e.status === 400 || e.status === 404) {
        this.pause();
        this.phase = "failed";
        this.problem = "Couldn’t open Chief. Check the installation and Claude login on the mini.";
        this.render();
      } else this.reconnectLater();
    }
  }

  receive(kind, frame) {
    const log = this.log;
    const wasBusy = this.busy;
    if (kind === "taken_over") return this.lost(frame.owner);
    if (kind === "ended") {
      if (frame.reason === "upgrade" || (frame.deliberate_stop === false && !frame.reason)) {
        if (frame.reason === "upgrade" && this.caught && frame.stream === log.stream && frame.session === this.session) {
          this.reload = frame;
        }
        return this.reconnectLater();
      }
      this.pause();
      this.status = frame;
      this.phase = "stopped";
      this.problem = frame.text;
      this.render();
      return;
    }
    if (kind === "attached") {
      if (frame.stream !== log.stream) {
        // Keep history strictly before the old live turns only after a confirmed handover.
        this.continued = this.reload && this.reload.stream === log.stream &&
          frame.continued_from === log.stream && frame.session === this.reload.session && log.blocks.length > 0;
        if (this.continued) {
          log.stream = frame.stream;
          log.seq = 0;
        } else log.reset(frame.stream);
        this.reload = null;
      }
      this.session = frame.session;
      this.status = frame;
      this.lease = frame.lease;
      this.phase = "catching";
      this.lastActivity = 0;
    } else if (kind === "caught_up") {
      if (frame.through !== log.seq) throw new Error("Missing events");
      this.caught = true;
      this.busy = frame.busy;
      this.phase = frame.ready ? "live" : "starting";
    } else {
      // Unnumbered reminders can restore pending permissions omitted by
      // exclusive replay. Never enable them before caught_up and ready.
      if (frame.seq != null) {
        if (frame.seq <= log.seq) return;
        if (frame.seq !== log.seq + 1) throw new Error("Missing event");
      }
      if (kind === "ready") {
        this.session = frame.session;
        const end = frame.before || 0;
        if (!this.continued) log.before = end;
        else if (log.before > end) log.before = 0;
        if (this.caught) this.phase = "live";
      }
      if (["user", "text", "tool", "permission"].includes(kind)) this.busy = true;
      if (["user", "text", "tool", "error"].includes(kind)) log.add(frame);
      if (kind === "error" && frame.busy != null) this.busy = frame.busy;
      if (kind === "end") this.busy = false;
      if (kind === "permission") this.permissions.set(frame.id, frame);
      if (kind === "resolved") this.permissions.delete(frame.id);
      if (frame.seq != null) log.seq = frame.seq;
    }
    if (this.caught && !this.painting) {
      this.painting = requestAnimationFrame(() => {
        this.painting = null;
        if (chat !== this) return;
        this.log.paint();
      });
    }
    if (kind === "text" && wasBusy && !log.scroller.hidden) return;
    if (this.caught || kind === "attached") this.render();
    // A deliberate open can fetch the most recent page of a resumed chat.
    // History counts as activity, so never fetch automatically on reconnect.
    if (this.phase === "live" && this.recent) {
      this.recent = false;
      if (!log.blocks.length && log.before) this.history();
    }
  }

  command(action, fields = {}) {
    if (action === "message" && !this.draft.files.length) {
      if (!this.send.disabled) this.draft.submit(action, fields);
      return;
    }
    if (!this.ready) return;
    this.draft.submit(action, { stream: this.log.stream, lease: this.lease, ...fields });
  }

  async read(action, fields = {}) {
    const lease = this.lease;
    const body = JSON.stringify({ stream: this.log.stream, lease, ...fields });
    try {
      const result = await request(this.path + "/" + action, { headers: this.headers, body });
      if (lease === this.lease) return result;
    } catch (e) {
      if (lease !== this.lease) return;
      if (e.status === 401) return expired();
      if (e.message === "chat_forbidden") return this.forbidden();
      if (action === "history" && e.message !== "lease_lost") this.problem = "Couldn’t load earlier messages. Try again.";
      else this.reconnectLater({ drain: true });
    }
  }

  activity() {
    if (this.phase !== "live" || !this.lease || Date.now() - this.lastActivity < 5000) return;
    this.lastActivity = Date.now();
    this.read("renew");
  }

  async history() {
    const log = this.log;
    if (this.phase !== "live" || !log.before || this.loading) return;
    const lease = this.lease;
    this.loading = true;
    this.problem = "";
    this.render();
    const page = await this.read("history", { before: log.before });
    if (lease !== this.lease) return;
    this.loading = false;
    if (page && page.before === log.before && page.next_before >= 0 && page.next_before < log.before) {
      log.before = page.next_before;
      log.prepend(page.frames);
    }
    this.render();
  }

  menu() {
    const lease = this.lease;
    const stop = button("destructive", () => {
      sheet.close();
      if (!this.ready || lease !== this.lease) return;
      if (!this.busy) return this.command("stop");
      showSheet("Stop Chief?", el("p", "", "This ends the current turn and denies pending permissions."),
        button("destructive", () => {
          sheet.close();
          if (lease === this.lease) this.command("stop");
        }, "Confirm stop"), button("secondary", () => sheet.close(), "Cancel"));
    }, "Stop Chief");
    stop.disabled = !this.ready;
    showSheet(this.project, this.lease && stop,
      button("secondary", () => { sheet.close(); account(); }, "Device and sign out"),
      button("secondary", () => sheet.close(), "Cancel"));
  }

  compose() {
    const draft = this.draft;
    const input = this.input = el("textarea");
    input.rows = 1;
    input.autocomplete = "off";
    input.enterKeyHint = "enter";
    input.placeholder = "Message Chief";
    input.setAttribute("aria-label", input.placeholder);
    input.oninput = () => {
      this.activity();
      draft.text = input.value;
      if (!draft.save()) this.render();
      this.resize();
      this.enable();
    };
    const picker = el("input");
    picker.type = "file";
    picker.multiple = picker.hidden = true;
    picker.onchange = () => {
      if (chat !== this || draft.pending || this.delivery) return;
      draft.attach([...picker.files]);
      picker.value = "";
      this.render();
    };
    this.attach = button("attach", () => picker.click(), icon("clip"));
    this.attach.setAttribute("aria-label", "Attach photos or files");
    this.send = button("send", () => {
      if (!this.send.disabled) this.command("message", { text: input.value });
    }, icon("send"));
    this.send.setAttribute("aria-label", "Send");
    return el("div", "composer", picker, this.attach, input, this.send);
  }

  addReference(reference) {
    const draft = this.draft;
    if (draft.text === this.delivery?.data.text) draft.text = "";
    draft.text += (draft.text ? "\n\n" : "") + reference + "\n";
    draft.save();
    this.syncDraft();
  }

  resize() {
    this.input.style.height = "auto";
    this.input.style.height = this.input.scrollHeight + 2 + "px";
    if (this.log.follow) this.log.bottom();
  }

  syncDraft() {
    this.input.value = this.draft.text;
    this.render();
    this.resize();
  }

  enable() {
    const draft = this.draft;
    this.attach.disabled = this.input.readOnly = !!this.delivery || draft.pending?.action === "message";
    const canQueue = device.can_chat && !signedOut && !draft.pending && !draft.unknown &&
      !["elsewhere", "failed", "stopped", "stopping", "unavailable"].includes(this.phase);
    this.send.disabled = !!this.delivery || !canQueue || draft.missing ||
      (draft.files.length && (!this.ready || this.busy)) ||
      (!this.input.value.trim() && !draft.files.length);
  }

  gate() {
    const action = (mode, text, style = "primary") => {
      const node = button(style, () => this.open(this.delivery && mode === "follow" ? "reconnect" : mode), text);
      node.disabled = !connected;
      return node;
    };
    if (this.phase === "unavailable") {
      return [el("h2", "", "Chief is unavailable"), device.can_chat ? "Project removed." : chatAccess()];
    }
    if (this.phase === "stopped") {
      const resume = this.status.session && this.status.stream;
      return [el("h2", "", "Chief is stopped"),
        resume && action("resume", "Resume conversation"),
        action("start", resume ? "Start new conversation" : "Start Chief", resume ? "secondary" : "primary"),
        action("follow", "Check again", "retry")];
    }
    if (this.phase === "elsewhere") {
      const mac = this.owner === "mac";
      return [el("h2", "", mac ? "Active on the Mac" : "Active on another device"),
        el("p", "", "Take over to continue here. This disconnects the other screen and keeps the conversation running."),
        action("takeover", "Take over"), action("follow", "Check again", "retry")];
    }
    if (this.phase === "failed") return [action("follow", "Try again")];
    if (this.phase === "live") return [];
    const label = {
      opening: "Looking for Chief…", connecting: "Connecting to Chief…", catching: "Catching up…",
      starting: "Starting Chief…", paused: "Chat paused", reconnecting: "Reconnecting…", stopping: "Stopping Chief…",
    }[this.phase];
    return [el("p", "meta", label)];
  }

  approval(prompt) {
    const answer = (allow) => {
      if (this.permissions.has(prompt.id)) this.command("permission", { id: prompt.id, allow });
    };
    const yes = button("primary", () => answer(true), "Allow");
    const no = button("secondary", () => answer(false), "Deny");
    yes.disabled = no.disabled = !this.ready;
    return el("section", "approval", el("div", "eyebrow", "Permission requested"),
      el("strong", "", prompt.tool), el("pre", "", prompt.text), el("p", "", prompt.reason),
      el("div", "choices", no, yes));
  }

  render() {
    this.delivery?.update();
    if (chat !== this) {
      if (!chat && this.delivery) drawStatus();
      return;
    }
    const draft = this.draft;
    this.enable();
    const gate = this.gate();
    const live = this.phase === "live";
    const empty = !this.log.blocks.length;
    this.log.older.disabled = this.loading || !live;
    this.log.older.textContent = this.loading ? "Loading…" : "Earlier messages";
    const landing = empty && !this.log.before;
    this.log.scroller.hidden = landing;
    this.card.hidden = !landing;
    this.composer.hidden = this.phase === "unavailable";
    const delivery = this.delivery && !this.delivery.warning && this.delivery.notice();
    this.tray.hidden = this.composer.hidden && !delivery;
    if (this.composer.hidden) {
      this.tray.replaceChildren(...(delivery ? [delivery] : []));
      this.card.replaceChildren(logo(), ...gate.filter(Boolean));
      return;
    }
    if (landing) {
      this.card.replaceChildren(logo(), ...gate.filter(Boolean));
      if (live) this.card.append(el("h2", "", "Talk to Chief"), el("p", "meta", this.project));
    } else this.card.replaceChildren();
    const tray = [];
    if (!landing && gate.length) tray.push(el("div", "gate", ...gate.filter(Boolean)));
    if (this.problem) tray.push(el("p", "meta", this.problem));
    if (live && this.busy) {
      const interrupt = button("interrupt", () => this.command("interrupt"), icon("stop"), "Interrupt");
      interrupt.disabled = !this.ready;
      tray.push(el("div", "working", el("span", "meta", this.permissions.size ? "Waiting for you" : "Chief is working…"),
        interrupt));
    }
    if (live && this.permissions.size) tray.push(this.approval(this.permissions.values().next().value));
    if (delivery) tray.push(delivery);
    if (draft.unknown) {
      const what = draft.unknown === "upload" ? "Upload interrupted. " : "";
      tray.push(el("div", "hint", what + "Delivery unconfirmed. Nothing will be resent. Check the conversation before sending again.",
        button("retry", () => {
          draft.unknown = null;
          draft.save();
          this.render();
        }, "I’ve checked")));
    } else if (draft.error) {
      tray.push(el("div", "warning", draft.error, !draft.pending && this.dismiss(() => { draft.error = ""; })));
    } else if (draft.pending) {
      tray.push(el("p", "meta", draft.pending.upload ? "Uploading files…" : "Sending…"));
    }
    if (draft.missing) tray.push(el("div", "warning", "Files weren’t kept after reload. Attach again or remove.",
      this.dismiss(() => { draft.missing = false; }, "Remove missing files")));
    if (draft.files.length) {
      tray.push(el("div", "files", ...draft.files.map((file, index) =>
        el("div", "file", el("span", "", file.name), el("span", "meta", Math.ceil(file.size / 1024) + " KB"),
          !draft.pending && this.dismiss(() => draft.files.splice(index, 1), "Remove " + file.name)))));
    }
    this.tray.replaceChildren(...tray);
    if (this.log.follow) this.log.bottom();
  }

  dismiss(action, label = "Dismiss") {
    const close = button("close", () => { action(); this.draft.save(); this.render(); }, icon("close"));
    close.setAttribute("aria-label", label);
    return close;
  }
}
