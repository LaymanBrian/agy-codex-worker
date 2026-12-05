const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const html = fs.readFileSync(process.argv[2]);
assert.ok(html.length < 94_000, `Panel bundle exceeds 94 KB: ${html.length}`);
const documentSource = html.toString();
assert.doesNotMatch(documentSource, /<script[^>]+\bsrc=|<link\b|@import\b|@font-face\b/i);
const script = documentSource.split('<script type="module">')[1].split("</script>")[0];
const tick = () => new Promise(setImmediate);

function iframe({hidden = true} = {}) {
  const sent = [], listeners = new Map(), timers = new Map(), frames = new Map(), intervals = new Map();
  const observed = [], attributes = {}, styles = {};
  const runClicks = new Map();
  const projectClicks = new Map(), periodClicks = new Map();
  let projectChange;
  let clock = 100, next = 0, disconnected = false, height = 211.2;
  const add = map => (callback, delay) => (map.set(++next, {callback, delay}), next);
  const parent = {postMessage(msg, origin) {
    assert.equal(origin, "*");
    sent.push(structuredClone(msg));
  }};
  let markup = "", rootTop = 0, drawer;
  const clamp = top => Math.min(top, markup.includes('class="usage-kpis"') ? 160 : 0);
  const root = {
    className: "", classList: {contains: name => root.className.split(" ").includes(name)},
    get scrollTop() { return rootTop; },
    set scrollTop(top) { rootTop = clamp(top); },
    get innerHTML() { return markup; },
    set innerHTML(html) {
      markup = html;
      rootTop = clamp(rootTop);
      let drawerTop = 0;
      drawer = {
        scrollLeft: 0,
        get scrollTop() { return drawerTop; },
        set scrollTop(top) { drawerTop = clamp(top); },
      };
    },
    querySelector(selector) {
      return selector === ".usage-panel" && markup.includes('class="usage-panel"') ? drawer : null;
    },
  };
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
    document: {
      body, documentElement: element, hidden, activeElement: null,
      addEventListener() {}, querySelector: () => null,
      querySelectorAll(selector) {
        const clicks = {"[data-select-run]": runClicks, "[data-usage-project]": projectClicks,
          "[data-usage-period]": periodClicks}[selector];
        if (!clicks) return [];
        clicks.clear();
        const attribute = selector.slice(1, -1);
        return [...root.innerHTML.matchAll(new RegExp(`${attribute}="([^"]+)"`, "g"))].map(([, id]) => ({
          getAttribute: () => id,
          addEventListener: (_event, callback) => clicks.set(id, callback)
        }));
      },
      getElementById(id) {
        if (id === "root") return root;
        if (id === "usage-project" && root.innerHTML.includes('id="usage-project"')) {
          return {addEventListener: (_event, callback) => { projectChange = callback; }};
        }
        return null;
      }
    },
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
  const context = {theme: "dark", styles: {variables: {"--color-background-primary": "#111"}}};
  const initialize = () => emit({id: 0, result: {protocolVersion: "2026-01-26", hostCapabilities: capabilities, hostInfo, hostContext: context}});
  return {
    sent, listeners, parent, timers, intervals, frames, observed, attributes, styles, style,
    root, el: element, body, app: ctx.Re, capabilities, hostInfo, context, emit, reply, initialize,
    timeout: delay => fire(timers, delay), frame: () => fire(frames, undefined), active,
    selectRun: id => runClicks.get(id)(),
    selectProject: value => projectChange({target: {value}}),
    clickProject: key => projectClicks.get(key)(),
    clickPeriod: period => periodClicks.get(period)(),
    resize(value) { height = value; onResize(); }, advance(ms) { clock += ms; },
    disconnected: () => disconnected,
    calls: name => sent.filter(m => m.method === "tools/call" && m.params.name === name),
  };
}

async function protocol() {
  const f = iframe();
  assert.deepEqual(f.sent, [{
    jsonrpc: "2.0", id: 0, method: "ui/initialize",
    params: {appCapabilities: {}, appInfo: {name: "Codex Worker", version: "0.2.0"}, protocolVersion: "2026-01-26"}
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
const result = (f, structuredContent) => f.emit({method: "ui/notifications/tool-result", params: {structuredContent, content: []}});

async function fallbackWithLateResult() {
  const f = iframe();
  f.initialize();
  await tick();
  f.emit({method: "ui/notifications/tool-input", params: {arguments: {conversation_id: "conv"}}});
  f.timeout(450);
  assert.match(f.root.innerHTML, /正在加载运行记录/);
  assert.equal(f.calls("list_runs").length, 1);
  assert.equal(f.calls("get_codex_usage").length, 1);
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
  assert.equal(f.calls("get_codex_usage").length, 1, "late result should not restart usage");
  assert.match(f.root.innerHTML, /class="filter-label">对话:|class="filter-label">My conversation/);
  f.reply(detail, {...run, events: [{kind: "commentary", text: "original timeline response"}], latest_seq: 1});
  await tick();
  assert.match(f.root.innerHTML, /original timeline response/);
  assert.equal(f.calls("get_run_events").length, 1, "late result must use the original detail request");
  f.reply(f.calls("get_codex_usage")[0], {period: "all", source: "snapshot_miss", snapshot_available: false});
  await tick();
  assert.equal(f.calls("get_codex_usage")[1].params.arguments.mode, "full");
  f.reply(f.calls("get_codex_usage")[1], {period: "all", source: "full", totals: {total_tokens: 12}});
  await tick();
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
  assert.equal(f.calls("get_codex_usage").length, 1);
  f.reply(f.calls("get_run_events")[0], {...run, events: []});
  f.reply(f.calls("get_codex_usage")[0], {period: "all", source: "snapshot_miss", snapshot_available: false});
  await tick();
  f.reply(f.calls("get_codex_usage")[1], {period: "all", source: "full", totals: {total_tokens: 12}});
  await tick();
  f.app.close();

  const inline = iframe();
  inline.initialize();
  await tick();
  inline.emit({method: "ui/notifications/tool-input", params: {arguments: {prompt: "Inline preview"}}});
  result(inline, {...run, prompt_preview: "Inline preview"});
  inline.timeout(450);
  assert.match(inline.root.innerHTML, /Inline preview/);
  assert.equal(inline.calls("list_runs").length, 0);
  assert.equal(inline.calls("get_codex_usage").length, 0);
  inline.app.close();
}

async function userSelectionSurvivesLateDefault() {
  const other = {...run, run_id: "two", conversation_id: "other", conversation_title: "Another conversation"};
  const runs = [run, other];
  for (const selectedId of [undefined, run.run_id]) {
    const f = iframe();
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

async function teardownClearsPanelTimers() {
  const f = iframe({hidden: false});
  f.initialize();
  await tick();
  result(f, panel);
  f.reply(f.calls("get_run_events")[0], {...run, status: "running", events: []});
  f.reply(f.calls("get_codex_usage")[0], {
    period: "all", source: "snapshot", snapshot_available: true, totals: {total_tokens: 12}
  });
  await tick();
  assert.deepEqual([...f.intervals.values()].map(t => t.delay).sort((a, b) => a - b), [350, 500, 3000]);
  assert.ok(f.active(f.timers, 450));
  assert.ok(f.active(f.timers, 800));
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

async function projectFiltersStayIsolatedWithinOnePeriod() {
  const f = iframe();
  f.initialize();
  await tick();
  result(f, panel);
  const a = {project_key: "/a/shared", project_path: "/a/shared", display_name: "shared — /a/shared", runs: 1};
  const b = {project_key: "/b/shared", project_path: "/b/shared", display_name: "shared — /b/shared", runs: 1};
  const hostile = {project_key: '/repo/"<script>', project_path: '/repo/"<script>',
    display_name: "<img src=x onerror=alert(1)>", runs: 1};
  const unknown = {project_key: "unknown", display_name: "Unknown project", runs: 1};
  const catalog = [a, b, hostile, unknown];
  const calls = () => f.calls("get_codex_usage");
  function usage(request, tokens, project, projects = catalog) {
    const {period, mode} = request.params.arguments;
    f.reply(request, {
      period, source: mode, project_filter: project?.project_key ?? null, snapshot_available: true,
      totals: {total_tokens: tokens}, today: {total_tokens: tokens}, projects,
      by_project: project ? [{...project, total_tokens: tokens}] : catalog,
      by_model: [{model: `model-${tokens}`, total_tokens: tokens}],
      heatmap: {days: [{date: "2026-12-03", runs: 1, total_tokens: tokens, level: 1}]},
    });
  }
  usage(calls()[0], 12);
  await tick();
  usage(calls()[1], 15);
  await tick();
  assert.match(f.root.innerHTML, /按项目汇总/);
  assert.match(f.root.innerHTML, /按模型明细/);
  assert.match(f.root.innerHTML, /全部项目/);
  assert.match(f.root.innerHTML, /未知项目/);
  assert.match(f.root.innerHTML, /&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.match(f.root.innerHTML, /\/repo\/&quot;&lt;script&gt;/);
  assert.doesNotMatch(f.root.innerHTML, /<img src=x|<script/);

  f.root.scrollTop = 76;
  f.root.querySelector(".usage-panel").scrollTop = 54;
  f.clickProject(a.project_key);
  assert.equal(f.root.scrollTop, 0, "the loading view is too short to keep the panel offset");
  assert.equal(f.root.querySelector(".usage-panel").scrollTop, 0);
  assert.match(f.root.innerHTML, /value="\/a\/shared" selected/);
  assert.match(f.root.innerHTML, /shared — \/b\/shared/);
  assert.doesNotMatch(f.root.innerHTML, /model-15/);
  f.selectProject(b.project_key);
  assert.deepEqual(calls().slice(2).map(call => call.params.arguments), [
    {period: "all", project: a.project_key, mode: "snapshot"},
    {period: "all", project: b.project_key, mode: "snapshot"},
  ]);
  usage(calls()[2], 101, a);
  await tick();
  assert.equal(calls().length, 4, "a stale snapshot must not start a full request");
  usage(calls()[3], 202, b, [b]);
  await tick();
  assert.equal(f.root.scrollTop, 76, "uncached project switch restores the panel offset");
  assert.equal(f.root.querySelector(".usage-panel").scrollTop, 54, "uncached switch restores drawer scroll");
  assert.match(f.root.innerHTML, /model-202/);
  assert.match(f.root.innerHTML, /shared — \/a\/shared/, "a stale catalog must not replace full options");

  f.root.scrollTop = 89;
  f.root.querySelector(".usage-panel").scrollTop = 62;
  f.selectProject(a.project_key);
  f.reply(calls()[5], {period: "all", project_filter: a.project_key, source: "snapshot_miss"});
  await tick();
  assert.equal(f.root.scrollTop, 0, "a snapshot miss keeps the shorter loading view");
  usage(calls()[6], 120, a);
  await tick();
  assert.equal(f.root.scrollTop, 89, "full data restores scroll after a snapshot miss");
  assert.equal(f.root.querySelector(".usage-panel").scrollTop, 62);
  usage(calls()[4], 220, b, [b]);
  await tick();
  assert.match(f.root.innerHTML, /value="\/a\/shared" selected/);
  assert.match(f.root.innerHTML, /model-120/);
  assert.match(f.root.innerHTML, /2026-12-03 · 1 次 · 120 tok/);
  assert.doesNotMatch(f.root.innerHTML, /model-220/);

  f.clickPeriod("7d");
  assert.deepEqual(calls().at(-1).params.arguments, {period: "7d", project: a.project_key, mode: "snapshot"});
  f.clickPeriod("all");
  assert.match(f.root.innerHTML, /model-120/, "switching periods restores the selected project's cache");
  f.clickProject(a.project_key);
  assert.deepEqual(calls().at(-1).params.arguments, {period: "all", mode: "snapshot"});
  assert.match(f.root.innerHTML, /model-15/, "clearing the project restores the all-projects cache");
  f.app.close();
}

const watchdog = setTimeout(() => { throw new Error("Panel bridge test did not settle"); }, 4_000);
(async () => {
  await protocol();
  await fallbackWithLateResult();
  await resultBeforeFallback();
  await userSelectionSurvivesLateDefault();
  await cancellationClearsLoadingAndPanelResultRestartsListPolling();
  await projectFiltersStayIsolatedWithinOnePeriod();
  await teardownClearsPanelTimers();
})().finally(() => clearTimeout(watchdog)).catch(error => { console.error(error); process.exitCode = 1; });
