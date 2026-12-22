// Streamed Markdown arrives as text deltas. Produce the same inert tokens as
// packet briefs. Leave unsupported markup literal. Never parse HTML.
function chatProse(text) {
  // Bound tokenization and DOM growth for very large tool-generated answers.
  // Preserve the complete text even when it is mostly markup.
  if (text.length > 65536 || text.split(/[\n|`*]/, 4097).length > 4096) {
    return el("article", "plain", text);
  }
  function inline(line) {
    const parts = [];
    const marks = /`([^`\n]+)`|(!?)\[([^\]\n]{1,512})\]\((https?:\/\/[^\s()]+)\)|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*/gi;
    let from = 0;
    for (const match of line.matchAll(marks)) {
      if (from < match.index) parts.push(line.slice(from, match.index));
      const [source, code, image, label, href, bold, italic] = match;
      if (code) parts.push(["code", code]);
      else if (href) parts.push(image ? label : ["a", href, label]);
      else parts.push([bold ? "strong" : "em", bold || italic]);
      from = match.index + source.length;
    }
    if (from < line.length) parts.push(line.slice(from));
    return parts;
  }
  const tokens = [];
  let fence, list, table;
  for (const line of text.split(/\r?\n/)) {
    if (fence) {
      if (line.trim() === fence) fence = null;
      else tokens.at(-1)[1][1] += line + "\n";
      continue;
    }
    const bullet = line.match(/^\s*(?:[-*+]|(\d+)[.)])\s+(.+)/);
    if (bullet) {
      const type = bullet[1] ? "ol" : "ul";
      if (list?.[0] !== type) {
        list = bullet[1] ? [type, Number(bullet[1])] : [type];
        tokens.push(list);
      }
      list.push(["li", ...inline(bullet[2])]);
      table = null;
      continue;
    }
    list = null;
    if (line.startsWith("|") && line.endsWith("|") && line.length > 2) {
      if (!table) {
        table = ["tbody"];
        tokens.push(["table", table]);
      }
      const cells = line.slice(1, -1).split("|").map(s => s.trim());
      if (!cells.every(c => /^:?-+:?$/.test(c))) {
        table.push(["tr", ...cells.map(c => [table.length === 1 ? "th" : "td", ...inline(c)])]);
      }
      continue;
    }
    table = null;
    const start = line.match(/^ {0,3}(`{3,}|~{3,})/);
    const heading = line.match(/^(#{1,6})\s+(.+)/);
    if (start) {
      fence = start[1];
      tokens.push(["pre", ["code", ""]]);
    } else if (heading) tokens.push(["h" + heading[1].length, ...inline(heading[2])]);
    else if (line.startsWith("> ")) tokens.push(["blockquote", ...inline(line.slice(2))]);
    else if (line.trim()) tokens.push(["p", ...inline(line)]);
  }
  return prose(tokens);
}

function chatBlock(block) {
  if (block.type === "user") return el("div", "mine plain", block.text);
  if (block.type === "tool") return el("div", "tool meta", icon("terminal"), block.tool);
  if (block.type === "error") return el("p", "error", block.text);
  return el("div", "answer", el("strong", "speaker", logo(), "Chief"), chatProse(block.text));
}

// Keep the cursor with its display state in memory. Coalesce deltas into a
// single block and paint at most once per frame, even on a long disk replay.
class Transcript {
  constructor(loadEarlier) {
    this.older = button("older", () => {
      if (this.start) this.prepend([]);
      else loadEarlier();
    }, "Earlier messages");
    this.list = el("div", "messages");
    this.scroller = el("div", "transcript", this.older, this.list);
    this.latest = button("latest", () => this.bottom(), icon("down"), "Latest");
    this.scroller.onscroll = () => {
      const s = this.scroller;
      this.latest.hidden = this.follow = s.scrollHeight - s.scrollTop - s.clientHeight < 36;
    };
    this.reset();
  }

  reset(stream) {
    this.stream = stream;
    this.blocks = [];
    this.seq = this.before = this.start = this.shown = 0;
    this.latest.hidden = this.older.hidden = this.follow = true;
    this.list.replaceChildren();
  }

  add(frame) {
    const last = this.blocks.at(-1);
    if (frame.type === "text" && last?.type === "text") {
      last.text += frame.text;
      last.changed = true;
    } else this.blocks.push({ ...frame });
  }

  bottom() {
    this.latest.hidden = this.follow = true;
    this.scroller.scrollTop = this.scroller.scrollHeight;
  }

  paint() {
    const count = this.blocks.length;
    // On initial replay and while following, leave older blocks off screen
    // until requested. Never drop the reader's place while scrolling back.
    if (this.follow && count - this.start > 100) {
      this.start = this.shown = count - 50;
      this.list.replaceChildren();
    }
    this.older.hidden = !this.start && !this.before;
    const last = this.blocks[this.shown - 1];
    if (this.shown > this.start && last.changed) {
      this.list.lastChild.replaceWith(chatBlock(last));
      last.changed = false;
    }
    if (count > this.shown) {
      for (let i = this.shown; i < count; i++) this.list.append(chatBlock(this.blocks[i]));
      this.shown = count;
    }
    if (this.follow) this.bottom();
  }

  prepend(page) {
    const anchor = this.list.firstChild;
    const top = anchor?.getBoundingClientRect().top;
    this.blocks.unshift(...page);
    this.shown += page.length;
    const end = this.start + page.length;
    this.start = Math.max(0, end - 50);
    this.list.prepend(...this.blocks.slice(this.start, end).map(chatBlock));
    this.older.hidden = !this.start && !this.before;
    if (anchor) {
      this.follow = false;
      this.scroller.scrollTop += anchor.getBoundingClientRect().top - top;
    } else this.bottom();
  }
}
