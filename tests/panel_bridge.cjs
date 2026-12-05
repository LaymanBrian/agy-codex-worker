const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync(process.argv[2]);
assert.ok(html.length <= 105_000, `Panel bundle exceeds 105 KB: ${html.length}`);
const documentSource = html.toString();
assert.doesNotMatch(documentSource, /<script[^>]+\bsrc=|<link\b|@import\b|@font-face\b/i);
for (const token of ["--color-background-primary", "--color-text-primary", "--color-border-primary",
  "--color-ring-primary", "--font-sans"]) assert.ok(documentSource.includes(`var(${token},`), token);
assert.match(documentSource, /color-scheme: light dark/);
assert.match(documentSource, /\.project-option\[data-active\] \{ box-shadow: .*var\(--ring\)/);
const script = documentSource.split('<script type="module">')[1].split("</script>")[0];
const tick = () => new Promise(setImmediate);

// A small DOM fixture for the panel's generated markup, focus, and event handlers.
function panelDom() {
  const escape = value => String(value).replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  const decode = value => value.replace(/&(amp|quot|lt|gt);/g, (_, name) => ({amp: "&", quot: '"', lt: "<", gt: ">"})[name]);
  const voidTags = new Set(["br", "hr", "input", "img", "path", "rect", "circle", "line"]);
  const listeners = new Map();
  let focused = null;

  class Element {
    constructor(tag, attributes = {}, parent = null) {
      Object.assign(this, {tag, attributes, parent, children: [], listeners: new Map(), style: {}, scrollLeft: 0, scrollTop: 0});
      this.classList = {
        contains: name => this.className.split(" ").includes(name),
        toggle: (name, on) => {
          const classes = new Set(this.className.split(" ").filter(Boolean));
          if (on ?? !classes.has(name)) classes.add(name);
          else classes.delete(name);
          this.className = [...classes].join(" ");
        }
      };
    }
    get id() { return this.attributes.id || ""; }
    get className() { return this.attributes.class || ""; }
    set className(value) { this.attributes.class = value; }
    get dataset() {
      return Object.fromEntries(Object.entries(this.attributes).filter(([name]) => name.startsWith("data-"))
        .map(([name, value]) => [name.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()), value]));
    }
    get hidden() { return this.hasAttribute("hidden"); }
    set hidden(value) { if (value) this.setAttribute("hidden", ""); else this.removeAttribute("hidden"); }
    get offsetTop() { return this.parent?.children.filter(child => child instanceof Element).indexOf(this) * 24 || 0; }
    get offsetHeight() { return 24; }
    get clientHeight() { return 72; }
    getAttribute(name) { return this.attributes[name] ?? null; }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    removeAttribute(name) { delete this.attributes[name]; }
    hasAttribute(name) { return Object.hasOwn(this.attributes, name); }
    get innerHTML() { return this.children.map(child => child instanceof Element ? child.outerHTML : child).join(""); }
    set innerHTML(html) {
      this.children = [];
      const stack = [this];
      for (const token of html.match(/<\/?[\w:-]+(?:\s[^<>]*?)?\s*\/?>|[^<]+/g) || []) {
        const host = stack.at(-1);
        if (token.startsWith("</")) { if (stack.length > 1 && host.tag === token.slice(2, -1)) stack.pop(); }
        else if (token.startsWith("<")) {
          const [, tag, raw] = /^<([\w:-]+)(.*?)\/?>$/s.exec(token);
          const attrs = Object.fromEntries([...raw.matchAll(/([^\s=]+)(?:="([^"]*)")?/g)]
            .map(([, name, value = ""]) => [name, decode(value)]));
          const child = new Element(tag, attrs, host);
          host.children.push(child);
          if (!voidTags.has(tag) && !token.endsWith("/>")) stack.push(child);
        } else host.children.push(token);
      }
      if (this.id === "usage-content" && !html.includes('class="usage-kpis"')) this.parent.scrollTop = 0;
    }
    get outerHTML() {
      const attrs = Object.entries(this.attributes).map(([name, value]) => ` ${name}="${escape(value)}"`).join("");
      return `<${this.tag}${attrs}>${voidTags.has(this.tag) ? "" : `${this.innerHTML}</${this.tag}>`}`;
    }
    get textContent() { return decode(this.innerHTML.replace(/<[^>]*>/g, "")); }
    set textContent(text) { this.children = [escape(text)]; }
    matches(selector) {
      return selector.split(",").some(part => {
        const pieces = part.trim().match(/\[[^\]]*\]|[^\s]+/g) || [];
        const current = pieces.pop();
        if (pieces.length && !this.parent?.closest(pieces.join(" "))) return false;
        if (current[0] === "#") return current.slice(1) === this.id;
        if (current[0] === ".") {
          const [classes, exclude] = current.split(":not(.");
          return classes.slice(1).split(".").every(name => this.classList.contains(name))
            && (!exclude || !this.classList.contains(exclude.slice(0, -1)));
        }
        if (current[0] === "[") {
          const [, name, value] = /^\[([^=\]]+)(?:="(.*)")?\]$/.exec(current);
          return value === undefined ? this.hasAttribute(name) : this.getAttribute(name) === value.replace(/\\(.)/g, "$1");
        }
        return this.tag === current;
      });
    }
    closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector); }
    contains(element) { return element === this || Boolean(element?.parent && this.contains(element.parent)); }
    querySelectorAll(selector) {
      return this.children.filter(child => child instanceof Element).flatMap(child =>
        [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    addEventListener(name, callback) { this.listeners.set(name, callback); }
    focus() { focused = this; }
    click() { dispatch(this, "click"); }
  }

  const root = new Element("div", {id: "root"});
  function dispatch(target, type, key) {
    assert.ok(target, `Missing target for ${type}: ${key || ""}`);
    const event = {target, key, preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; }};
    if (listeners.get(type)?.capture) listeners.get(type).callback(event);
    for (let node = target; node && !event.stopped; node = node.parent) node.listeners.get(type)?.(event);
    if (!event.stopped && !listeners.get(type)?.capture) listeners.get(type)?.callback(event);
    if (type === "keydown" && !event.defaultPrevented && target.tag === "button" && ["Enter", " "].includes(key)) target.click();
    return event;
  }
  return {
    root, dispatch, get activeElement() { return focused; },
    addEventListener(name, callback, {capture = false} = {}) { listeners.set(name, {callback, capture}); },
    querySelector: selector => root.querySelector(selector),
    querySelectorAll: selector => root.querySelectorAll(selector),
    getElementById: id => id === "root" ? root : root.querySelector(`#${id}`),
  };
}

function iframe({hidden = true, hostContext = {}} = {}) {
  const sent = [], listeners = new Map(), timers = new Map(), frames = new Map(), intervals = new Map();
  const observed = [], attributes = {}, styles = {};
  let clock = 100, next = 0, disconnected = false, height = 211.2;
  const add = map => (callback, delay) => (map.set(++next, {callback, delay}), next);
  const parent = {postMessage(msg, origin) {
    assert.equal(origin, "*");
    sent.push(structuredClone(msg));
  }};
  const dom = panelDom(), {root} = dom;
  const style = {height: "25px", setProperty: (name, value) => { styles[name] = value; }};
  const element = {
    style, classList: {toggle() {}},
    setAttribute: (name, value) => { attributes[name] = value; },
    getBoundingClientRect() {
      assert.equal(style.height, "max-content");
      return {height};
    },
  };
  const body = {};
  let onResize;
  const window = {
    parent, innerWidth: 399.2, setTimeout: add(timers), setInterval: add(intervals),
    clearInterval: id => intervals.delete(id),
    addEventListener: (name, callback) => listeners.set(name, callback),
    removeEventListener: (name, callback) => {
      assert.equal(listeners.get(name), callback);
      listeners.delete(name);
    },
  };
  const ctx = vm.createContext({
    console, window,
    document: Object.assign(dom, {body, documentElement: element, hidden}),
    CSS: {escape: value => String(value).replace(/["\\]/g, "\\$&")},
    Date: class extends Date { static now() { return clock; } },
    setTimeout: add(timers), clearTimeout: id => timers.delete(id),
    requestAnimationFrame: add(frames), cancelAnimationFrame: id => frames.delete(id),
    ResizeObserver: class {
      constructor(cb) { onResize = cb; }
      observe(node) { observed.push(node); }
      disconnect() { disconnected = true; }
    },
  });
  vm.runInContext(script, ctx, {filename: "app.html"});
  const emit = (msg, source = parent) => listeners.get("message")?.({source, data: {jsonrpc: "2.0", ...msg}});
  const reply = (request, structuredContent) => emit({id: request.id, result: {structuredContent, content: []}});
  const active = (map, delay) => [...map].find(([, value]) => value.delay === delay);
  const fire = (map, delay) => {
    const entry = active(map, delay);
    assert.ok(entry, `missing callback for delay ${delay}`);
    const [id, {callback}] = entry;
    map.delete(id);
    callback();
  };
  const capabilities = {serverTools: {}}, hostInfo = {name: "Antigravity", version: "1"};
  const context = {theme: "dark", styles: {variables: {"--color-background-primary": "#111"}}, ...hostContext};
  const initialize = () => emit({id: 0, result: {protocolVersion: "2026-01-26", hostCapabilities: capabilities, hostInfo, hostContext: context}});
  return {
    sent, listeners, parent, timers, intervals, frames, observed, attributes, styles, style,
    root, el: element, body, app: ctx.Re, capabilities, hostInfo, context, emit, reply, initialize,
    timeout: delay => fire(timers, delay), frame: () => fire(frames, undefined), active,
    dom,
    click(selector) {
      const target = root.querySelector(selector);
      assert.ok(target, selector);
      target.focus();
      target.click();
    },
    key(selector, key) { return dom.dispatch(root.querySelector(selector), "keydown", key); },
    selectRun(id) { this.click(`[data-select-run="${id}"]`); },
    clickPeriod(period) { this.click(`[data-usage-period="${period}"]`); },
    page(page) { this.click(`[data-panel-page="${page}"]`); },
    resize(value) { height = value; onResize(); }, advance(ms) { clock += ms; },
    disconnected: () => disconnected,
    calls: name => sent.filter(m => m.method === "tools/call" && m.params.name === name),
  };
}

async function protocol() {
  const f = iframe();
  assert.deepEqual(f.sent, [{
    jsonrpc: "2.0", id: 0, method: "ui/initialize",
    params: {appCapabilities: {}, appInfo: {name: "agy-codex-worker", version: "0.2.0"}, protocolVersion: "2026-01-26"}
  }]);
  assert.ok(f.active(f.timers, 60_000));
  f.emit({id: "ignored", method: "ping"}, {});
  assert.equal(f.sent.length, 1);
  f.initialize();
  await tick();
  assert.deepEqual(f.sent[1], {jsonrpc: "2.0", method: "ui/notifications/initialized"});
  assert.deepEqual(f.app.getHostContext(), f.context);
  assert.deepEqual(f.app.getHostCapabilities(), f.capabilities);
  assert.deepEqual(f.app.getHostVersion(), f.hostInfo);
  assert.equal(f.attributes["data-theme"], "dark");
  assert.equal(f.style.colorScheme, "dark");
  assert.equal(f.styles["--color-background-primary"], "#111");
  f.emit({method: "ui/notifications/host-context-changed", params: {theme: "light", styles: {
    variables: {"--color-background-primary": "#fff", "--color-ring-primary": "#2463a5", "--font-sans": "system-ui"},
  }}});
  assert.equal(f.attributes["data-theme"], "light");
  assert.equal(f.style.colorScheme, "light");
  assert.equal(f.styles["--color-background-primary"], "#fff");
  assert.equal(f.styles["--color-ring-primary"], "#2463a5");
  assert.equal(f.styles["--font-sans"], "system-ui");
  f.emit({method: "ui/notifications/host-context-changed", params: f.context});

  const seen = {};
  f.app.onhostcontextchanged = changes => { seen.context = changes; };
  f.emit({method: "ui/notifications/host-context-changed", params: {theme: "light", locale: "zh-CN"}});
  assert.deepEqual(seen.context, {theme: "light", locale: "zh-CN"});
  assert.deepEqual(structuredClone(f.app.getHostContext()), {...f.context, ...seen.context});
  assert.deepEqual(f.observed, [f.el, f.body]);
  f.frame();
  assert.deepEqual(f.sent[2], {jsonrpc: "2.0", method: "ui/notifications/size-changed", params: {width: 400, height: 212}});
  assert.equal(f.style.height, "25px");
  f.resize(211.2);
  f.frame();
  assert.equal(f.sent.length, 3, "unchanged resize should not send");
  f.resize(310.2);
  f.resize(311.2);
  assert.equal(f.frames.size, 1);
  f.frame();
  assert.deepEqual(f.sent.at(-1).params, {width: 400, height: 312});

  for (const [event, property, params] of [
    ["tool-input", "ontoolinput", {arguments: {run_id: "one"}}],
    ["tool-input-partial", "ontoolinputpartial", {arguments: {run_id: "on"}}],
    ["tool-result", "ontoolresult", {structuredContent: {view: "panel"}, content: []}],
    ["tool-cancelled", "ontoolcancelled", {reason: "user"}],
  ]) {
    f.app[property] = data => { seen[property] = data; };
    f.emit({method: `ui/notifications/${event}`, params});
    assert.deepEqual(seen[property], params);
  }
  f.emit({id: "ping", method: "ping"});
  assert.deepEqual(f.sent.at(-1), {jsonrpc: "2.0", id: "ping", result: {}});
  f.emit({id: 103, method: "not/a/method"});
  assert.deepEqual(f.sent.at(-1), {jsonrpc: "2.0", id: 103, error: {code: -32601, message: "Method not found"}});
  const tool = f.app.callServerTool({name: "list_runs", arguments: {limit: 30}, _meta: {trace: "panel", progressToken: "replaced"}});
  assert.deepEqual(f.sent.at(-1), {
    jsonrpc: "2.0", id: 1, method: "tools/call",
    params: {name: "list_runs", arguments: {limit: 30}, _meta: {trace: "panel", progressToken: 1}}
  });
  const initialTimer = f.active(f.timers, 60_000)[0];
  f.emit({method: "notifications/progress", params: {progressToken: 99, progress: 1}});
  assert.equal(f.active(f.timers, 60_000)[0], initialTimer);
  f.emit({method: "notifications/progress", params: {progressToken: "1", progress: 1}});
  assert.notEqual(f.active(f.timers, 60_000)[0], initialTimer);
  f.reply({id: 1}, {runs: []});
  assert.deepEqual(await tool, {structuredContent: {runs: []}, content: []});
  assert.equal(f.active(f.timers, 60_000), undefined);

  const link = f.app.openLink({url: "https://example.com"});
  assert.deepEqual(f.sent.at(-1), {jsonrpc: "2.0", id: 2, method: "ui/open-link", params: {url: "https://example.com"}});
  f.emit({id: 2, result: {isError: false}});
  assert.deepEqual(await link, {isError: false});
  const pane = f.app.request({method: "com.google.antigravity/toggle-aux-pane", params: {tabType: "fileView", uri: "file:///run"}});
  assert.deepEqual(f.sent.at(-1), {
    jsonrpc: "2.0", id: 3, method: "com.google.antigravity/toggle-aux-pane", params: {tabType: "fileView", uri: "file:///run"}
  });
  f.emit({id: "3", error: {code: -32603, message: "cannot open", data: {retry: true}}});
  await assert.rejects(pane, {code: -32603, message: "MCP error -32603: cannot open", data: {retry: true}});

  const slow = f.app.callServerTool({name: "list_runs"}, {timeout: 25});
  f.timeout(25);
  await assert.rejects(slow, {code: -32001, message: "MCP error -32001: Request timed out"});
  assert.deepEqual(f.sent.at(-1), {
    jsonrpc: "2.0", method: "notifications/cancelled",
    params: {requestId: 4, reason: "McpError: MCP error -32001: Request timed out"}
  });
  const capped = f.app.callServerTool({name: "list_runs"}, {timeout: 25, maxTotalTimeout: 50});
  f.advance(50);
  f.emit({method: "notifications/progress", params: {progressToken: 5, progress: 1}});
  await assert.rejects(capped, {code: -32001, message: "MCP error -32001: Maximum total timeout exceeded"});
  assert.equal(f.active(f.timers, 25), undefined);

  const abort = new AbortController();
  const aborted = f.app.callServerTool({name: "list_runs"}, {onprogress: undefined, signal: abort.signal});
  assert.deepEqual(f.sent.at(-1).params, {name: "list_runs"});
  abort.abort("tab closed");
  await assert.rejects(aborted, {code: -32001, message: "MCP error -32001: tab closed"});
  assert.deepEqual(f.sent.at(-1).params, {requestId: 6, reason: "tab closed"});

  const pending = f.app.request({method: "ping"});
  f.resize(410);
  f.app.close();
  await assert.rejects(pending, {message: "MCP error -32000: Connection closed"});
  assert.equal(f.listeners.has("message"), false);
  assert.equal(f.frames.size, 0);
  assert.equal(f.disconnected(), true);
  assert.equal(f.active(f.timers, 60_000), undefined);
}

const run = {run_id: "one", status: "done", cwd: ".", conversation_id: "conv", conversation_title: "My conversation"};
const panel = {view: "panel", selected_run_id: "one", runs: [run], active_conversation_id: "conv"};
const panelContext = {toolInfo: {tool: {name: "open_codex_panel"}}};
const result = (f, structuredContent) => f.emit({method: "ui/notifications/tool-result", params: {structuredContent, content: []}});

async function fallbackWithLateResult() {
  const f = iframe({hostContext: panelContext});
  f.initialize();
  await tick();
  f.emit({method: "ui/notifications/tool-input", params: {arguments: {conversation_id: "conv"}}});
  f.timeout(450);
  assert.match(f.root.innerHTML, /正在加载运行记录/);
  assert.equal(f.calls("list_runs").length, 1);
  assert.equal(f.calls("get_codex_usage").length, 0);
  assert.doesNotMatch(f.root.innerHTML, /id="usage-page"|toggle-usage-btn/);
  const list = f.calls("list_runs")[0];
  f.emit({id: list.id, error: {code: -32603, message: "offline"}});
  await tick();
  assert.match(f.root.innerHTML, /运行记录加载失败/);
  assert.doesNotMatch(f.root.innerHTML, /暂无运行记录/);

  const [, poll] = f.active(f.intervals, 3000);
  poll.callback();
  f.reply(f.calls("list_runs")[1], {runs: [run]});
  await tick();
  assert.doesNotMatch(f.root.innerHTML, /运行记录加载失败/);
  assert.match(f.root.innerHTML, /正在加载过程记录/);
  assert.equal(f.calls("get_run_events").length, 1);
  const detail = f.calls("get_run_events")[0];
  result(f, panel);
  assert.equal(f.calls("get_codex_usage").length, 0, "late panel result should not start usage");
  assert.match(f.root.innerHTML, /class="filter-label">对话:|class="filter-label">My conversation/);
  f.reply(detail, {...run, events: [{kind: "commentary", text: "original timeline response"}], latest_seq: 1});
  await tick();
  assert.match(f.root.innerHTML, /original timeline response/);
  assert.equal(f.calls("get_run_events").length, 1, "late result must use the original detail request");
  f.app.close();
}

async function resultBeforeFallback() {
  const f = iframe();
  f.initialize();
  await tick();
  result(f, panel);
  f.timeout(450);
  assert.equal(f.calls("list_runs").length, 0);
  assert.equal(f.calls("get_run_events").length, 1);
  assert.equal(f.calls("get_codex_usage").length, 0);
  assert.equal(f.root.querySelector('[data-panel-page="runs"]').getAttribute("aria-pressed"), "true");
  f.reply(f.calls("get_run_events")[0], {...run, events: []});
  await tick();
  f.app.close();

  const inline = iframe({hostContext: {toolInfo: {tool: {name: "start_codex_task"}}, containerDimensions: {maxHeight: 400}}});
  inline.initialize();
  await tick();
  inline.timeout(450); // Host metadata identifies an inline card before its first notification.
  assert.equal(inline.calls("list_runs").length, 0);
  inline.emit({method: "ui/notifications/tool-input", params: {arguments: {prompt: "Inline preview"}}});
  result(inline, {...run, status: "running", prompt_preview: "Inline preview"});
  assert.equal(inline.styles["--inline-max-height"], "400px");
  assert.ok(inline.active(inline.intervals, 350));
  assert.equal(inline.calls("get_run_events").length, 1);
  assert.doesNotMatch(inline.root.innerHTML, /data-panel-page|usage-toolbar/);
  assert.match(inline.root.innerHTML, /Inline preview/);
  assert.equal(inline.calls("list_runs").length, 0);
  assert.equal(inline.calls("get_codex_usage").length, 0);
  inline.app.close();
}

async function unknownInvocationWaitsForAnExplicitSignal() {
  const inline = iframe({hostContext: {displayMode: "inline", containerDimensions: {maxHeight: 400}}});
  inline.initialize();
  await tick();
  inline.advance(1_000);
  inline.timeout(450);
  assert.equal(inline.calls("list_runs").length, 0);
  assert.doesNotMatch(inline.root.innerHTML, /data-panel-page/);
  result(inline, {...run, status: "running", prompt_preview: "Slow inline result"});
  assert.match(inline.root.innerHTML, /Slow inline result/);
  assert.doesNotMatch(inline.root.innerHTML, /data-panel-page/);
  assert.equal(inline.calls("list_runs").length, 0);
  assert.equal(inline.calls("get_codex_usage").length, 0);
  assert.ok(inline.active(inline.intervals, 350));
  inline.app.close();

  for (const signal of ["tool-result", "host-context-changed"]) {
    const f = iframe();
    f.initialize();
    await tick();
    f.timeout(450);
    assert.equal(f.calls("list_runs").length, 0);
    if (signal === "tool-result") result(f, panel);
    else f.emit({method: "ui/notifications/host-context-changed", params: panelContext});
    assert.equal(f.root.querySelector('[data-panel-page="runs"]').getAttribute("aria-pressed"), "true");
    assert.equal(f.calls("list_runs").length, signal === "tool-result" ? 0 : 1);
    assert.equal(f.calls("get_codex_usage").length, 0);
    f.app.close();
  }
}

async function userSelectionSurvivesLateDefault() {
  const other = {...run, run_id: "two", conversation_id: "other", conversation_title: "Another conversation"};
  const runs = [run, other];
  for (const selectedId of [undefined, run.run_id]) {
    const f = iframe({hostContext: panelContext});
    f.initialize();
    await tick();
    f.timeout(450);
    f.reply(f.calls("list_runs")[0], {runs});
    await tick();
    const timeline = () => f.calls("get_run_events");
    assert.equal(timeline()[0].params.arguments.run_id, "one");
    f.selectRun("two");
    result(f, {...panel, runs, selected_run_id: selectedId});
    assert.match(f.root.innerHTML, /data-select-run="two"[^>]+aria-pressed="true"/);
    f.reply(timeline()[0], {...run, events: [{kind: "commentary", text: "stale timeline"}]});
    await tick();
    assert.doesNotMatch(f.root.innerHTML, /stale timeline/);
    assert.deepEqual(timeline().map(call => call.params.arguments.run_id), ["one", "two"]);
    f.reply(timeline()[1], {...other, events: [{kind: "commentary", text: "user's timeline"}]});
    await tick();
    assert.match(f.root.innerHTML, /user's timeline/);
    if (selectedId === undefined) {
      result(f, {view: "panel", runs: [other, run], selected_run_id: "one"});
      assert.match(f.root.innerHTML, /data-select-run="one"[^>]+aria-pressed="true"/);
      assert.equal(timeline()[2].params.arguments.run_id, "one");
    }
    f.app.close();
  }
}

async function cancellationClearsLoadingAndPanelResultRestartsListPolling() {
  const f = iframe();
  f.initialize();
  await tick();
  result(f, panel);
  const initial = f.calls("get_run_events")[0];
  assert.match(f.root.innerHTML, /正在加载过程记录/);
  assert.ok(f.active(f.intervals, 3000));
  f.emit({method: "ui/notifications/tool-cancelled", params: {reason: "user"}});
  assert.equal(f.intervals.size, 0);
  assert.match(f.root.innerHTML, /id="retry-run-btn"/);
  assert.doesNotMatch(f.root.innerHTML, /正在加载过程记录/);
  f.reply(initial, {...run, events: [{kind: "commentary", text: "discard cancelled detail"}]});
  await tick();
  assert.doesNotMatch(f.root.innerHTML, /discard cancelled detail/);
  result(f, panel);
  const [pollId, poll] = f.active(f.intervals, 3000);
  result(f, panel);
  assert.equal(f.intervals.size, 1);
  assert.equal(f.active(f.intervals, 3000)[0], pollId);
  poll.callback();
  assert.equal(f.calls("list_runs").length, 1);
  assert.equal(f.calls("get_run_events").length, 2);
  f.reply(f.calls("get_run_events")[1], {...run, events: []});
  await tick();
  assert.doesNotMatch(f.root.innerHTML, /正在加载过程记录|过程记录加载失败/);
  f.app.close();
}

const project = (key, name, tokens) => ({
  project_key: key, project_path: key === "unknown" ? null : key, project_name: name,
  display_name: name === "shared" ? `${name} — ${key}` : name,
  runs: 1, input_tokens: tokens - 1, cached_input_tokens: 1, output_tokens: 1, total_tokens: tokens,
});
const projectA = project("/a/shared", "shared", 7);
const projectB = project("/b/shared", "shared", 5);
const unknown = project("unknown", "Unknown project", 1);
const hostile = project('/repo/"<script>', "<img src=x onerror=alert(1)>", 2);
const catalog = [projectA, projectB, hostile, unknown];

function replyUsage(f, request, tokens, projects = catalog) {
  const {period, mode, project: filter} = request.params.arguments;
  f.reply(request, {
    period, source: mode, project_filter: filter ?? null, snapshot_available: true,
    snapshot_created_at: 1796256000, totals: {total_tokens: tokens}, today: {total_tokens: tokens}, projects,
    by_project: filter ? [{...catalog.find(p => p.project_key === filter), total_tokens: tokens}] : catalog,
    by_model: [{model: `model-${tokens}`, total_tokens: tokens}],
    heatmap: {days: [{date: "2026-12-03", runs: 1, total_tokens: tokens, level: 1}]},
  });
}

async function returningToAUsageFilterStartsAFreshGeneration() {
  for (const staleMode of ["snapshot", "full"]) {
    const f = iframe();
    f.initialize();
    await tick();
    result(f, panel);
    f.page("usage");
    const calls = () => f.calls("get_codex_usage");
    if (staleMode === "full") {
      replyUsage(f, calls()[0], 10);
      await tick();
    }
    const staleAll = calls().at(-1);
    assert.equal(staleAll.params.arguments.mode, staleMode);
    f.clickPeriod("7d");
    const staleOther = calls().at(-1);
    f.clickPeriod("all");
    const freshAll = calls().at(-1);
    assert.notEqual(freshAll.id, staleAll.id);
    assert.deepEqual(freshAll.params.arguments, {period: "all", mode: "snapshot"});
    const count = calls().length;
    replyUsage(f, staleAll, 91);
    replyUsage(f, staleOther, 97);
    await tick();
    assert.equal(calls().length, count, "obsolete results never start reconciliation");
    assert.doesNotMatch(f.root.innerHTML, /model-91|model-97/);
    replyUsage(f, freshAll, 23);
    await tick();
    assert.match(f.root.innerHTML, /model-23/);
    assert.equal(calls().at(-1).params.arguments.mode, "full");
    replyUsage(f, calls().at(-1), 34);
    await tick();
    assert.match(f.root.innerHTML, /model-34/);
    f.app.close();
  }
}

async function pageLifecycleDiscardsStaleRepliesAndCatchesUpRuns() {
  const f = iframe();
  f.initialize();
  await tick();
  const running = {...run, status: "running"};
  result(f, {...panel, runs: [running]});
  const timeline = () => f.calls("get_run_events"), list = () => f.calls("list_runs"), usage = () => f.calls("get_codex_usage");
  f.reply(timeline()[0], {...running, events: [{kind: "log", message: "initial timeline"}], latest_seq: 4});
  await tick();
  f.active(f.intervals, 3000)[1].callback();
  assert.deepEqual(timeline()[1].params.arguments, {run_id: "one", since_seq: 4});
  f.root.querySelector("#runs-page").scrollTop = 66;
  f.page("usage");
  assert.equal(f.intervals.size, 0);
  assert.equal(f.root.querySelector("#runs-page"), null);
  assert.equal(usage()[0].params.arguments.mode, "snapshot");
  f.reply(list()[0], {runs: []});
  f.reply(timeline()[1], {...running, events: [{kind: "log", message: "stale timeline"}], latest_seq: 80});
  replyUsage(f, usage()[0], 35);
  await tick();
  assert.equal(usage()[1].params.arguments.mode, "full");

  f.page("runs");
  assert.deepEqual([...f.intervals.values()].map(t => t.delay).sort((a, b) => a - b), [350, 500, 3000]);
  assert.equal(list().length, 2, "Runs catches up immediately rather than waiting for the interval");
  assert.deepEqual(timeline()[2].params.arguments, {run_id: "one", since_seq: 4});
  assert.equal(f.root.querySelector("#runs-page").scrollTop, 66);
  assert.match(f.root.innerHTML, /data-select-run="one"[^>]+aria-pressed="true"/);
  assert.match(f.root.innerHTML, /class="filter-label">对话:|class="filter-label">My conversation/);
  assert.doesNotMatch(f.root.innerHTML, /stale timeline|usage-kpis|usage-toolbar/);
  f.reply(list()[1], {runs: [running]});
  f.reply(timeline()[2], {...running, events: [{kind: "log", message: "catch-up event"}], latest_seq: 5});
  await tick();
  assert.match(f.root.innerHTML, /catch-up event/);

  f.page("usage");
  assert.equal(usage()[2].params.arguments.mode, "snapshot");
  f.reply(usage()[1], {period: "all", source: "full", totals: {total_tokens: 99}, by_model: [{model: "late-full"}]});
  await tick();
  assert.match(f.root.innerHTML, /model-35/, "re-entry restores checkpoint cache");
  assert.doesNotMatch(f.root.innerHTML, /late-full/);
  f.page("runs");
  replyUsage(f, usage()[2], 22);
  await tick();
  assert.equal(usage().length, 3, "late snapshot cannot start a full call");
  f.app.close();
}

async function teardownClearsPanelTimers() {
  const f = iframe({hidden: false});
  f.initialize();
  await tick();
  result(f, panel);
  f.reply(f.calls("get_run_events")[0], {...run, status: "running", events: []});
  await tick();
  assert.deepEqual([...f.intervals.values()].map(t => t.delay).sort((a, b) => a - b), [350, 500, 3000]);
  f.page("usage");
  replyUsage(f, f.calls("get_codex_usage")[0], 12);
  await tick();
  assert.equal(f.intervals.size, 0);
  assert.ok(f.active(f.timers, 450));
  assert.ok(f.active(f.timers, 50));
  f.emit({id: "teardown", method: "ui/resource-teardown", params: {}});
  await tick();
  assert.deepEqual(f.sent.at(-1), {jsonrpc: "2.0", id: "teardown", result: {}});
  assert.equal(f.intervals.size, 0);
  assert.equal(f.timers.size, 0);
  assert.equal(f.frames.size, 0);
  assert.equal(f.listeners.has("message"), false);
  assert.equal(f.calls("get_codex_usage").length, 1, "teardown must not start a full usage reconciliation");
}

async function projectPickerPreservesFocusAndTracksTableSelection() {
  const f = iframe();
  f.initialize();
  await tick();
  result(f, panel);
  f.page("usage");
  const calls = () => f.calls("get_codex_usage");
  const page = f.root.querySelector("#usage-page");
  const trigger = f.root.querySelector("#usage-project");
  const listbox = f.root.querySelector(".project-listbox");
  const active = () => f.dom.getElementById(trigger.getAttribute("aria-activedescendant"));
  const selector = "#usage-project";

  assert.equal(trigger.getAttribute("role"), "combobox");
  assert.equal(trigger.getAttribute("aria-haspopup"), "listbox");
  assert.equal(trigger.getAttribute("aria-controls"), listbox.id);
  assert.equal(listbox.getAttribute("role"), "listbox");
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.equal(listbox.hidden, true);
  assert.equal(f.root.querySelector("select"), null);

  replyUsage(f, calls()[0], 15);
  await tick();
  assert.match(f.root.innerHTML, /按项目汇总/);
  assert.match(f.root.innerHTML, /按模型汇总/);
  assert.match(f.root.innerHTML, /--share:47%/);
  assert.doesNotMatch(f.root.innerHTML, /<img src=x|<script/);
  page.scrollTop = 76;
  f.root.querySelector(".project-usage").scrollLeft = 31;
  f.click(selector);
  assert.equal(listbox.hidden, false);
  const options = listbox.querySelectorAll('[role="option"]');
  assert.equal(options.length, 5);
  for (const option of options) assert.ok(option.classList.contains("project-option"), option.id);
  assert.equal(active().textContent.trim().startsWith("全部项目"), true);
  assert.match(listbox.innerHTML, /shared<\/span><span class="project-path">\/a\/shared/);
  assert.match(listbox.innerHTML, /shared<\/span><span class="project-path">\/b\/shared/);
  assert.match(listbox.innerHTML, /Unknown project/);
  assert.match(listbox.innerHTML, /\/repo\/&quot;&lt;script&gt;/);
  f.key(selector, "End");
  assert.equal(active().dataset.projectOption, "unknown");
  f.key(selector, "Home");
  f.key(selector, "ArrowDown");
  f.key(selector, "ArrowDown");
  f.key(selector, "ArrowUp");
  assert.equal(active().dataset.projectOption, projectA.project_key);
  assert.equal(active().getAttribute("aria-selected"), "false");
  assert.equal(calls().length, 2, "keyboard focus does not change the query until commit");

  listbox.scrollTop = 19;
  replyUsage(f, calls()[1], 20, [projectB, hostile, projectA, unknown]);
  await tick();
  assert.equal(f.dom.activeElement, trigger, "full results do not mount a new combobox trigger");
  assert.equal(trigger.getAttribute("aria-expanded"), "true");
  assert.equal(active().dataset.projectOption, projectA.project_key, "catalog reordering preserves the active key");
  assert.equal(listbox.scrollTop, 19);
  assert.equal(page.scrollTop, 76);
  assert.equal(f.root.querySelector(".project-usage").scrollLeft, 31);
  assert.match(f.root.innerHTML, /model-20/);

  f.key(selector, "Escape");
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.equal(listbox.hidden, true);
  assert.equal(trigger.getAttribute("aria-activedescendant"), null);
  assert.equal(f.dom.activeElement, trigger);
  f.click(selector);
  f.click("#usage-sync");
  assert.equal(listbox.hidden, true);
  f.click(selector);
  assert.equal(f.key(selector, "Tab").defaultPrevented, undefined, "Tab closes without trapping focus");
  assert.equal(listbox.hidden, true);
  f.click(selector);
  f.key(selector, "ArrowDown");
  assert.equal(active().dataset.projectOption, projectB.project_key);
  f.key(selector, "Enter");
  assert.deepEqual(calls()[2].params.arguments, {period: "all", project: projectB.project_key, mode: "snapshot"});
  assert.equal(trigger.getAttribute("title"), projectB.project_key);
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.doesNotMatch(f.root.innerHTML, /model-20/, "another project's totals must not be shown as selected");

  replyUsage(f, calls()[2], 202, [projectB]);
  await tick();
  assert.equal(page.scrollTop, 76, "a shorter loading screen does not lose the scroll offset");
  assert.deepEqual(calls()[3].params.arguments, {period: "all", project: projectB.project_key, mode: "full"});
  f.click(selector);
  f.key(selector, "Home");
  f.key(selector, " "); // Commit All projects.
  const allSnapshot = calls()[4];
  assert.deepEqual(allSnapshot.params.arguments, {period: "all", mode: "snapshot"});
  assert.match(f.root.innerHTML, /model-20/, "clearing the filter restores the cached full view");

  const button = `[data-usage-project="${projectA.project_key}"] button`;
  f.root.querySelector(button).focus();
  f.key(button, "Enter");
  assert.deepEqual(calls()[5].params.arguments, {period: "all", project: projectA.project_key, mode: "snapshot"});
  assert.equal(f.root.querySelector(button), null, "the uncached filter replaces the focused row");
  assert.equal(f.dom.activeElement, trigger, "focus falls back to the combobox outside the content region");
  replyUsage(f, allSnapshot, 205);
  replyUsage(f, calls()[3], 220, [projectB]);
  await tick();
  assert.equal(calls().length, 6, "stale replies cannot advance the wrong filter");
  replyUsage(f, calls()[5], 240);
  await tick();
  f.emit({id: calls()[6].id, error: {code: -32603, message: "offline"}});
  await tick();
  assert.equal(f.root.querySelector(button).getAttribute("aria-pressed"), "true");
  assert.equal(f.root.querySelector("#usage-error").hidden, false);
  assert.match(f.root.innerHTML, /model-240/, "failed reconciliation retains the visible snapshot");
  f.click("#retry-usage-btn");
  assert.equal(f.dom.activeElement.id, "refresh-usage-btn");
  assert.deepEqual(calls()[7].params.arguments, {period: "all", project: projectA.project_key, mode: "snapshot"});
  f.key(button, "Enter");
  assert.deepEqual(calls()[8].params.arguments, {period: "all", mode: "snapshot"}, "selected row toggles off by keyboard");
  f.key(button, " ");
  assert.equal(calls().length, 10, "Space on a project row starts a new filter generation");
  assert.equal(trigger.getAttribute("title"), projectA.project_key);
  f.clickPeriod("7d");
  assert.deepEqual(calls().at(-1).params.arguments, {period: "7d", project: projectA.project_key, mode: "snapshot"});
  replyUsage(f, calls().at(-1), 8);
  await tick();
  replyUsage(f, calls().at(-1), 9);
  await tick();
  f.click("#refresh-usage-btn");
  assert.deepEqual(calls().at(-1).params.arguments, {period: "7d", project: projectA.project_key, mode: "snapshot"});
  f.click(selector);
  f.click('[data-project-option="unknown"]');
  assert.equal(listbox.hidden, true);
  assert.equal(f.dom.activeElement, trigger);
  assert.deepEqual(calls().at(-1).params.arguments, {period: "7d", project: "unknown", mode: "snapshot"});
  f.app.close();
}

const watchdog = setTimeout(() => { throw new Error("Panel bridge test did not settle"); }, 4_000);
(async () => {
  await protocol();
  await fallbackWithLateResult();
  await resultBeforeFallback();
  await unknownInvocationWaitsForAnExplicitSignal();
  await userSelectionSurvivesLateDefault();
  await cancellationClearsLoadingAndPanelResultRestartsListPolling();
  await pageLifecycleDiscardsStaleRepliesAndCatchesUpRuns();
  await returningToAUsageFilterStartsAFreshGeneration();
  await projectPickerPreservesFocusAndTracksTableSelection();
  await teardownClearsPanelTimers();
})().finally(() => clearTimeout(watchdog)).catch(error => { console.error(error); process.exitCode = 1; });
