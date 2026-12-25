// One unresolved decision per target and one text message per project.
// Only a saved "waiting" request can run. Everything else (including a
// recovery copy from an older build) can only look up its original receipt.
const prefix = "sm.pending.";
const deliveryWindow = 5 * 60 * 1000;
const deliveries = new Map();

function messagePath(project) {
  return projectPath(project) + "chat/message";
}

function decisionPath() {
  return detailPath() + (route.screen === "packet" ? "/decision" : "/review");
}

function submit(body) {
  const { screen, project, detail, id } = route;
  body.device_id = device.device_id;
  body.history_id = detail.history_id;
  body.deliver_by = Date.now() + deliveryWindow;
  const title = detail.title || detail.summary;
  queueDelivery({ screen, project, id, title, path: decisionPath(), deadline: body.deliver_by,
    body: JSON.stringify(body) });
}

function queueDelivery(data) {
  const key = prefix + device.device_id + "." + data.path;
  const item = new Delivery(key, { ...data, waiting: true });
  if (deliveries.has(data.path)) return;
  // Serialize creation with other pages sharing this pairing. Don't replace
  // an existing receipt, even if its storage event hasn't arrived yet.
  deliveries.set(data.path, item);
  item.creating = true;
  item.lock(null, () => {
    item.save(item.value);
    item.creating = false;
    message = "";
    item.update();
    draw();
  });
}

function restoreDeliveries(firstLoad = false) {
  if (!device) return;
  const stem = prefix + device.device_id;
  try {
    const keys = new Set(Object.keys(localStorage).filter(k => k === stem || k.startsWith(stem + ".")));
    for (const item of deliveries.values()) {
      if (!keys.has(item.key) && !item.creating) item.detach();
    }
    for (const key of keys) {
      const raw = localStorage.getItem(key);
      if (!raw) continue;
      const data = JSON.parse(raw);
      const prior = deliveries.get(data.path);
      if (prior && JSON.stringify(prior.value) === raw) continue;
      prior?.detach();
      const item = new Delivery(key, data);
      item.restored = firstLoad && data.waiting;
      deliveries.set(data.path, item);
    }
  } catch {
    message = "Can’t read saved requests on this phone. Check the mini before trying again.";
  }
}

addEventListener("storage", event => {
  if (!device || !event.key?.startsWith(prefix + device.device_id)) return;
  restoreDeliveries();
  checkDeliveries();
  draw();
});

function checkDeliveries() {
  for (const item of deliveries.values()) item.update();
}

class Delivery {
  constructor(key, value) {
    this.key = key;
    this.device = device.device_id;
    this.isMessage = value.screen === "chief";
    this.load(value);
  }

  load(value) {
    this.value = value;
    this.data = JSON.parse(value.body);
    this.waitKey = this.isMessage && chatPrefix + "wait." + this.device + "." + this.data.request_id;
  }

  get current() {
    return !signedOut && device?.device_id === this.device && deliveries.get(this.value.path) === this;
  }

  get allowed() {
    return this.isMessage ? device.can_chat : device.can_write;
  }

  get chief() {
    return this.isMessage && chiefs.get(this.value.project);
  }

  get changed() {
    const { session, stream } = this.value;
    const view = this.chief;
    return view?.phase === "live" && (session ? session !== view.session : stream && stream !== view.log.stream);
  }

  get deadline() {
    const base = this.value.deadline;
    if (!this.waitKey || !this.value.waiting) return base;
    try { return Math.max(base, Number(localStorage.getItem(this.waitKey))); }
    catch { return base; }
  }

  get overdue() {
    return this.value.waiting && this.busySince == null && !(Date.now() < this.deadline);
  }

  get label() {
    const { project, title } = this.value;
    return this.isMessage ? "Chief · " + project :
      [actions[this.data.action]?.[0], project, title].filter(Boolean).join(" · ");
  }

  pauseWarning() {
    this.observer?.disconnect();
    this.observer = null;
    clearTimeout(this.warningTimer);
  }

  removeWarning() {
    this.pauseWarning();
    this.warning?.remove();
    this.warning = null;
  }

  // Keep this row in place across updates and navigation, including entry
  // into Chief. A second saved action may be below the status area's fold.
  showWarning() {
    if (!this.warning) {
      const current = this.value;
      const label = this.isMessage ? this.label + " · " + this.data.text : this.label;
      this.warning = el("div", "delivery restored",
        el("div", "", el("strong", "", "About to send…"), el("p", "preview", label)),
        button("retry", () => this.cancel(current, false), "Cancel"));
      statusLine.append(this.warning);
    }
    if (this.observer || document.hidden) return;
    const observer = this.observer = new IntersectionObserver(entries => {
      if (this.observer !== observer || document.hidden) return;
      if (entries.at(-1).intersectionRatio < .99) return;
      observer.disconnect();
      this.warningTimer = setTimeout(() => {
        if (document.hidden || this.observer !== observer) return;
        this.restored = false;
        this.removeWarning();
        this.update();
        draw();
      }, 5000);
    }, { threshold: .99 });
    observer.observe(this.warning);
  }

  detach() {
    this.removeWarning();
    clearTimeout(this.timer);
    deliveries.delete(this.value.path);
    if (this.chief && this.chief !== chat) this.chief.close();
  }

  // The lock covers the check and mutation, including a missed-ID handover.
  // An older page or a delayed tap must never resurrect a cancelled request.
  async lock(expected, work) {
    try {
      await navigator.locks.request(this.key, async () => {
        if (!this.current) return;
        if (localStorage.getItem(this.key) !== (expected && JSON.stringify(expected))) {
          restoreDeliveries();
          checkDeliveries();
          return draw();
        }
        await work();
      });
    } catch {
      if (!this.current) return;
      if (!expected) this.detach();
      this.problem = message = expected ? "Can’t update the saved request. Check the mini before trying again." :
        "Can’t save a recovery copy on this phone. Nothing sent.";
      if (this.isMessage) draftFor(this.value.project).error = message;
      draw();
    }
  }

  save(value) {
    localStorage.setItem(this.key, JSON.stringify(value));
    if (this.waitKey) localStorage.removeItem(this.waitKey);
    this.load(value);
  }

  // Keep the absolute deadline through every attempt. Only time observed
  // waiting on this conversation's connected turn earns an extension.
  update() {
    if (!this.current || this.creating || this.problem || this.posting || this.cancelling) return;
    clearTimeout(this.timer);
    const value = this.value;
    const live = connected && !document.hidden && !signedOut && this.allowed;
    if (value.waiting) {
      const view = this.chief;
      const now = Date.now();
      if (this.restored) {
        if (this.allowed && !this.overdue && !this.changed) this.showWarning();
        else this.removeWarning();
      }
      if (live && view?.phase === "live" && view.busy && !this.changed && !this.overdue) {
        this.busySince ??= now;
        return;
      }
      if (this.busySince != null) {
        // A pagehide can be the last synchronous callback before a reload.
        // Save only a deadline for this ID. Writing the request itself
        // outside the lock could resurrect a cancellation in another tab.
        const deadline = this.deadline + Math.max(0, now - this.busySince);
        this.busySince = null;
        try { localStorage.setItem(this.waitKey, String(deadline)); }
        catch { /* Keep the earlier limit if storage filled up. */ }
      }
      if (this.overdue) {
        this.removeWarning();
        if (view && view !== chat) view.close();
        return;
      }
      this.timer = setTimeout(() => { this.update(); draw(); }, Math.max(1, this.deadline - now));
      if (!live) return;
      if (this.isMessage && !this.ready()) {
        if (projects.has(value.project) && !view) {
          chiefFor(value.project).update();
        }
        return;
      }
    }
    if (!live || this.restored) return;
    this.posting = true;
    this.lock(value, () => this.deliver()).finally(() => {
      this.posting = false;
      if (this.current) {
        this.update();
        draw();
      }
    });
  }

  ready() {
    const view = this.chief;
    return view?.ready && !view.busy && !this.changed;
  }

  async deliver() {
    if (!connected || document.hidden || !this.allowed) return;
    const replay = !this.value.waiting;
    const { path } = this.value;
    const deadline = this.deadline;
    const headers = { "X-Sm-Device": this.device };
    if (replay) headers["X-Sm-Replay"] = "1";
    else {
      if (this.restored || this.cancelling || this.overdue || (this.isMessage && !this.ready())) return;
      const data = { ...this.data };
      if (this.isMessage) {
        data.stream = this.chief.log.stream;
        data.lease = this.chief.lease;
        this.chief.lastActivity = Date.now();
        headers["X-Sm-Deliver-By"] = String(deadline);
      }
      // Commit the exact lookup before fetch. No cancellation from here
      // until the mini guarantees this ID can never run.
      const target = this.isMessage && { stream: data.stream, session: this.chief.session };
      this.save({ ...this.value, ...target, deadline, waiting: false, body: JSON.stringify(data) });
      draw();
      if (Date.now() >= deadline) {
        this.save({ ...this.value, waiting: true });
        return;
      }
    }

    let result;
    try {
      result = await request(path, { headers, body: this.value.body,
        signal: AbortSignal.timeout(this.isMessage ? 20000 : 10000) });
      if (this.isMessage && !result.delivered) throw new Failure(409, "delivery_unknown");
    } catch (e) {
      if (!this.current) return;
      if (e.message === "app_updated") return stop();
      if (e.status === 401) return expired();
      if (!(e instanceof Failure) || e.status >= 500 || e.status === 429) {
        this.checking = true;
        return disconnect();
      }
      if (e.message === "write_forbidden" || e.message === "chat_forbidden") {
        if (this.isMessage) device.can_chat = false;
        else device.can_write = false;
        return;
      }
      const refused = this.isMessage && ["lease_lost", "busy", "not_ready"].includes(e.message);
      if (deadline && (refused || ["request_not_received", "delivery_expired"].includes(e.message))) {
        this.newAttempt(e.message === "delivery_expired" ? 0 : deadline);
        if (refused && this.chief?.lease === this.data.lease) {
          this.chief.reconnectLater({ drain: true });
        }
        return;
      }
      return this.finish(null, e.message);
    }
    if (this.current) this.finish(result, null, replay);
  }

  newAttempt(deadline, here = false) {
    const data = { ...this.data };
    data.request_id = crypto.randomUUID();
    if (!this.isMessage) data.deliver_by = deadline;
    const target = here && { session: this.chief.session, stream: this.chief.log.stream };
    this.save({ ...this.value, ...target, waiting: true, body: JSON.stringify(data), deadline });
    this.checking = false;
  }

  finish(result, error, replay) {
    const { path, project, screen, id } = this.value;
    const reasons = {
      stale_packet: "Packet changed. Review it again before deciding.",
      history_changed: "Project changed. Review the latest copy before deciding.",
      handin_reviewed: "This hand-in has already been reviewed.",
      request_not_received: "The mini didn’t receive this action. Review and confirm again.",
      invalid_request: "The mini refused this request. Check the details before trying again.",
      request_too_large: "Text too long. Shorten it and try again.",
    };
    if (this.isMessage) {
      const draft = draftFor(project);
      if (result && draft.text === this.data.text) draft.text = "";
      if (error && !reasons[error]) draft.unknown = "message";
      draft.error = reasons[error] || "";
      draft.save();
      if (chat?.draft === draft) chat.syncDraft();
      else if (error) message = draft.error || "Chief delivery unconfirmed. Check the conversation in " + project + ".";
    } else {
      const active = route.detail && path === decisionPath();
      if (active && result) route.expectedState = result.state;
      if (active && ["stale_packet", "history_changed", "handin_reviewed"].includes(error)) route.detail = null;
      if (error === "stale_packet" && route.screen === "inbox" && !sheet.open && id) {
        navigate(screen, project, id);
      }
      message = result ? (replay ? "Recovered result · " : "Saved · ") + stateName(result.state) :
        reasons[error] || "Result uncertain. Check the project on the mini before deciding again.";
    }
    localStorage.removeItem(this.key);
    this.detach();
    if (!this.isMessage && connected) refresh(projects.get(project || route.project));
    draw();
  }

  cancel(value, discard) {
    this.cancelling = true;
    this.lock(value, () => {
      localStorage.removeItem(this.key);
      if (this.waitKey) localStorage.removeItem(this.waitKey);
      this.detach();
      if (this.isMessage && discard) {
        const draft = draftFor(value.project);
        if (draft.text === this.data.text) {
          draft.text = "";
          draft.save();
          if (chat?.draft === draft) chat.syncDraft();
        }
      }
      message = "Nothing sent.";
      draw();
    }).finally(() => { this.cancelling = false; });
  }

  notice() {
    const { waiting, project } = this.value;
    const data = this.data;
    const label = this.label;
    const review = waiting && (this.overdue || this.changed);
    const reason = this.isMessage ? "Chat access required." : "Write access required.";
    const status = this.problem || (!this.allowed ? reason : this.overdue ? "Five minutes passed. Send or discard?" :
      waiting && this.changed ? "Conversation changed. Send here or discard?" : "Sending…");
    const row = el("div", "delivery", el("strong", "", status));
    if (this.checking) row.append(el("p", "", "Reply missing. Checking delivery…"));
    if (this.isMessage && chat?.project !== project) {
      row.append(button("retry", () => navigate("chief", project), label, icon("next")));
      if (this.allowed) {
        if (this.chief?.phase === "elsewhere") row.append(el("p", "", "Open Chief to take over."));
        if (this.chief?.phase === "stopped") row.append(el("p", "", "Open Chief to resume."));
        if (this.chief?.permissions.size) row.append(el("p", "", "Chief needs permission."));
      }
    } else if (!this.isMessage) row.append(el("p", "", label));
    if (this.isMessage && this.allowed && (chat?.project !== project ? review : chat.draft.text !== data.text)) {
      row.append(el("p", "preview", data.text));
    }
    if (waiting) {
      const controls = el("div", "choices");
      const current = this.value;
      if (review && this.allowed && !this.problem) {
        const here = this.changed;
        controls.append(button("primary", () => this.lock(current, () => {
          if (!this.allowed || here !== this.changed) return;
          this.newAttempt(Date.now() + deliveryWindow, here);
          this.restored = false;
          this.update();
          draw();
        }), this.changed ? "Send here" : "Send now"));
      }
      controls.append(button("retry", () => this.cancel(current, review), review ? "Discard" : "Cancel"));
      row.append(controls);
    }
    return row;
  }
}
