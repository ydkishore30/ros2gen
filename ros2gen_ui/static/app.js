// ros2gen dashboard front end. Plain JS, no build step.
"use strict";

const TOKEN = document.querySelector('meta[name="ros2gen-token"]').content;
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const S = {
  graph: { nodes: [], topics: [], services: [], actions: [] }, procs: [], recorder: {}, trace: {},
  config: {}, launchables: [], sel: null, sub: "topics", showHidden: false, recNodes: new Set(), recTopics: new Set(),
  analysis: null, threadMode: "trace", chatId: null, focus: null, sort: { col: "name", dir: 1 },
};

// ------------------------------------------------------------------ api
async function api(path, body) {
  const opt = { headers: { "X-Token": TOKEN } };
  if (body !== undefined) { opt.method = "POST"; opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (!r.ok || j.error) throw new Error(j.error || `HTTP ${r.status}`);
  return j;
}
function toast(msg, bad = false) {
  const t = $("#toast"); t.textContent = msg; t.className = "toast" + (bad ? " bad" : "");
  clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.add("hidden"), bad ? 7000 : 2500);
}
async function act(fn, ok) { try { const r = await fn(); if (ok) toast(ok); return r; } catch (e) { toast(e.message, true); } }
const fmtHz = (hz) => hz == null ? "?" : hz >= 100 ? hz.toFixed(0) : hz.toFixed(1);
function fmtBytes(b) { if (b == null) return "?"; const u = ["B", "KB", "MB", "GB"]; let i = 0; while (b >= 1024 && i < 3) { b /= 1024; i++; } return b.toFixed(i ? 1 : 0) + " " + u[i]; }
const fmtUs = (us) => us >= 1000 ? (us / 1000).toFixed(2) + " ms" : us.toFixed(0) + " µs";
const shortType = (t) => (t || "").replace("/msg/", "/").replace("/srv/", "/").replace("/action/", "/");

// ------------------------------------------------------------------ tabs
$$("#tabs button").forEach((b) => b.onclick = () => {
  $$("#tabs button").forEach((x) => x.classList.toggle("active", x === b));
  $$(".tab").forEach((t) => t.classList.toggle("active", t.id === "tab-" + b.dataset.tab));
  if (b.dataset.tab === "threads") { refreshProcSelect(); drawTimelines(); }
  if (b.dataset.tab === "record") renderRecord();
});
$("#btn-chat-toggle").onclick = () => $("#chat").classList.toggle("closed");

// ------------------------------------------------------------------ live stream
function connect() {
  const es = new EventSource(`/api/stream?token=${encodeURIComponent(TOKEN)}`);
  es.addEventListener("snapshot", (e) => {
    const s = JSON.parse(e.data);
    S.graph = s.graph; S.procs = s.procs; S.recorder = s.recorder; S.trace = s.trace;
    renderAll();
  });
  es.addEventListener("trace", (e) => { S.analysis = JSON.parse(e.data); renderTrace(); });
  es.onerror = () => { $("#backend-badge").textContent = "disconnected"; $("#backend-badge").className = "badge"; };
}

async function init() {
  const st = await api("/api/state");
  S.config = st.config; S.launchables = st.launchables; S.graph = st.graph; S.procs = st.procs;
  S.recorder = st.recorder; S.trace = st.trace; S.traceAvail = st.trace_availability; S.recordings = st.recordings;
  S.demo = st.demo;
  if (st.trace && st.trace.events) { const t = await api("/api/trace"); S.analysis = t.analysis; }
  renderAll(); renderLaunch(); renderTrace(); renderRecordings();
  $("#chat-model").textContent = S.config.model || "";
  connect();
  setInterval(pollThreads, 500);
}

function renderAll() {
  const g = S.graph;
  const b = $("#backend-badge");
  b.textContent = g.backend === "demo" ? "DEMO (fake robot)" : `ROS 2 ${g.distro}`;
  b.className = "badge " + (g.backend === "demo" ? "demo" : "ros");
  $("#rec-badge").classList.toggle("hidden", !S.recorder.recording);
  renderNodes(); renderTable(); renderProcs(); renderDetail(true); renderRecStatus();
  if ($("#tab-record").classList.contains("active")) renderRecord(true);
  renderTraceStatus();
}

// ------------------------------------------------------------------ monitor: nodes
$("#show-hidden").onchange = (e) => { S.showHidden = e.target.checked; renderAll(); };
$("#node-filter").oninput = () => renderNodes();
const visible = (x) => S.showHidden || (!x.hidden && !x.internal);

function nodeProc(name) { return S.procs.find((p) => p.running && p.nodes.includes(name)); }

function renderNodes() {
  const f = $("#node-filter").value.toLowerCase();
  const nodes = S.graph.nodes.filter(visible).filter((n) => n.name.toLowerCase().includes(f));
  $("#node-count").textContent = `(${nodes.length})`;
  const ul = $("#node-list");
  ul.innerHTML = nodes.map((n) => {
    const st = S.lcState?.[n.name];
    const p = nodeProc(n.name);
    return `<li data-node="${esc(n.name)}" class="${S.sel?.node === n.name ? "sel" : ""}">
      <span class="grow" title="${esc(n.name)}">${esc(n.name)}</span>
      ${n.lifecycle ? `<span class="tag lc ${esc(st || "")}">${esc(st || "lifecycle")}</span>` : ""}
      ${p ? `<span class="tag run" title="started from dashboard, pid ${p.pid}">ours</span>` : ""}
      <span class="tag" title="publishers / subscriptions">${n.pubs.filter(visT).length}↑ ${n.subs.filter(visT).length}↓</span></li>`;
  }).join("") || `<li class="muted">no nodes</li>`;
  $$("li[data-node]", ul).forEach((li) => li.onclick = () => selectNode(li.dataset.node));
}
const visT = (t) => S.showHidden || !["/rosout", "/parameter_events"].includes(t.name);

function selectNode(name) { closeEcho(); S.sel = { node: name }; S.focus = { node: name }; renderNodes(); renderTable(); renderDetail(); loadLifecycle(name); }
function selectTopic(name) { closeEcho(); S.sel = { topic: name }; S.focus = { topic: name }; renderNodes(); renderTable(); renderDetail(); openEcho(name); }

// ------------------------------------------------------------------ monitor: tables
$$("#graph-subtabs button").forEach((b) => b.onclick = () => {
  S.sub = b.dataset.sub; S.sort = { col: "name", dir: 1 };
  $$("#graph-subtabs button").forEach((x) => x.classList.toggle("active", x === b)); renderTable();
});
$("#table-filter").oninput = () => renderTable();

function sortRows(rows) {
  const { col, dir } = S.sort;
  return rows.sort((a, b) => { const x = a[col] ?? -1, y = b[col] ?? -1; return (x > y ? 1 : x < y ? -1 : 0) * dir; });
}
function renderTable() {
  const g = S.graph, f = $("#table-filter").value.toLowerCase();
  const topics = g.topics.filter(visible), services = g.services.filter(visible), actions = g.actions;
  $("#cnt-topics").textContent = topics.length; $("#cnt-services").textContent = services.length; $("#cnt-actions").textContent = actions.length;
  let head, rows;
  const match = (x) => (x.name + " " + (x.types || []).join(" ")).toLowerCase().includes(f);
  if (S.sub === "topics") {
    head = [["name", "Topic"], ["type", "Type"], ["hz", "Hz"], ["bw", "Bandwidth"], ["npub", "Pub"], ["nsub", "Sub"]];
    rows = sortRows(topics.filter(match).map((t) => ({ ...t, type: t.types[0], npub: t.pubs.length, nsub: t.subs.length })));
    rows = rows.map((t) => `<tr class="click ${S.sel?.topic === t.name ? "sel" : ""}" data-topic="${esc(t.name)}">
      <td class="mono">${esc(t.name)}</td><td class="dim">${esc(shortType(t.type))}</td>
      <td class="num ${t.hz === 0 && t.npub ? "hz0" : ""}">${fmtHz(t.hz)}</td><td class="num">${t.bw == null ? "?" : fmtBytes(t.bw) + "/s"}</td>
      <td class="num" title="${esc(t.pubs.join("\n"))}">${t.npub}</td><td class="num" title="${esc(t.subs.join("\n"))}">${t.nsub}</td></tr>`);
  } else if (S.sub === "services") {
    head = [["name", "Service"], ["type", "Type"], ["node", "Server"]];
    rows = sortRows(services.filter(match).map((s) => ({ ...s, type: s.types[0], node: s.nodes.join(", ") })))
      .map((s) => `<tr><td class="mono">${esc(s.name)}</td><td class="dim">${esc(shortType(s.type))}</td><td class="dim">${esc(s.node)}</td></tr>`);
  } else {
    head = [["name", "Action"], ["type", "Type"], ["servers", "Servers"], ["clients", "Clients"]];
    rows = sortRows(actions.filter(match).map((a) => ({ ...a, type: a.types[0] })))
      .map((a) => `<tr><td class="mono">${esc(a.name)}</td><td class="dim">${esc(shortType(a.type))}</td><td class="dim">${esc(a.servers.join(", "))}</td><td class="dim">${esc(a.clients.join(", "))}</td></tr>`);
  }
  const t = $("#graph-table");
  t.innerHTML = `<thead><tr>${head.map(([k, l]) => `<th data-col="${k}">${l}${S.sort.col === k ? (S.sort.dir > 0 ? " ▲" : " ▼") : ""}</th>`).join("")}</tr></thead>
    <tbody>${rows.join("") || `<tr><td class="muted" colspan="6">nothing here</td></tr>`}</tbody>`;
  $$("th", t).forEach((th) => th.onclick = () => { const c = th.dataset.col; S.sort = { col: c, dir: S.sort.col === c ? -S.sort.dir : (c === "hz" || c === "bw" ? -1 : 1) }; renderTable(); });
  $$("tr[data-topic]", t).forEach((tr) => tr.onclick = () => selectTopic(tr.dataset.topic));
}

// ------------------------------------------------------------------ monitor: detail
let echoES = null, echoPaused = false, echoLast = null, echoCount = 0;
function closeEcho() { if (echoES) { echoES.close(); echoES = null; } }
function openEcho(topic) {
  echoPaused = false; echoCount = 0; echoLast = null;
  echoES = new EventSource(`/api/echo?topic=${encodeURIComponent(topic)}&token=${encodeURIComponent(TOKEN)}`);
  echoES.addEventListener("msg", (e) => {
    echoCount++; if (echoPaused) return; echoLast = JSON.parse(e.data);
    const box = $("#echo-box"); if (box) box.textContent = JSON.stringify(echoLast.msg, null, 2);
    const c = $("#echo-count"); if (c) c.textContent = `${echoCount} messages shown (max 10/s)`;
  });
  echoES.onerror = () => { const box = $("#echo-box"); if (box && !echoLast) box.textContent = "could not subscribe (type not installed here?)"; };
}

async function loadLifecycle(node) {
  const n = S.graph.nodes.find((x) => x.name === node);
  if (!n || !n.lifecycle) return;
  try {
    const lc = await api(`/api/lifecycle?node=${encodeURIComponent(node)}`);
    S.lcState = { ...(S.lcState || {}), [node]: lc.state }; S.lc = lc;
    renderNodes(); renderDetail();
  } catch (e) { S.lc = { node, error: e.message }; renderDetail(); }
}

function renderDetail(fromTick = false) {
  const d = $("#detail");
  if (!S.sel) return;
  if (S.sel.node) {
    const n = S.graph.nodes.find((x) => x.name === S.sel.node);
    if (!n) { d.innerHTML = `<div class="empty">${esc(S.sel.node)} is gone from the graph.</div>`; return; }
    if (fromTick && d.dataset.for === n.name && d.dataset.sig === sigOf(n)) return;
    d.dataset.for = n.name; d.dataset.sig = sigOf(n);
    const p = nodeProc(n.name);
    const lc = S.lc && S.lc.node === n.name ? S.lc : null;
    const list = (arr) => arr.length ? `<ul>${arr.map((x) => `<li><span class="mono">${esc(x.name)}</span> <span class="dim">${esc(shortType(x.types[0]))}</span></li>`).join("")}</ul>` : `<div class="dim">none</div>`;
    const userSrv = n.services.filter((s) => S.showHidden || !/(parameters|parameter_types|get_state|change_state|available_transitions|transition_graph|get_available_states)$/.test(s.name));
    d.innerHTML = `
      <div class="card-h"><span class="mono">${esc(n.name)}</span></div>
      <div class="row">
        ${p ? `<button class="danger" id="d-stop">Stop (pid ${p.pid})</button>` : ""}
        <button id="d-rec">Record this node</button>
        <button id="d-thr">Track threads</button>
        <button id="d-ask" class="ghost">Ask Claude</button>
      </div>
      ${!p && !n.lifecycle ? `<div class="dim">Not started from this dashboard, so it can't be stopped from here.</div>` : ""}
      ${n.lifecycle ? `<div class="sect">Lifecycle</div>
        ${lc?.error ? `<div class="dim">${esc(lc.error)}</div>` : lc ? `<div>state: <span class="tag ${esc(lc.state)}">${esc(lc.state)}</span></div>
        <div class="row">${lc.transitions.map((t) => `<button data-tr="${t.id}">${esc(t.label)}</button>`).join("")}</div>` : `<div class="dim">loading…</div>`}` : ""}
      <div class="sect">Publishes</div>${list(n.pubs.filter(visT))}
      <div class="sect">Subscribes</div>${list(n.subs.filter(visT))}
      <div class="sect">Services</div>${list(userSrv)}
      ${n.action_servers.length ? `<div class="sect">Action servers</div>${list(n.action_servers)}` : ""}
      ${n.action_clients.length ? `<div class="sect">Action clients</div>${list(n.action_clients)}` : ""}
      ${p ? `<div class="sect">Log</div><pre class="log" id="d-log"></pre>` : ""}`;
    if (p) { $("#d-stop").onclick = () => act(() => api("/api/proc/stop", { key: p.key }), "stopping…"); loadLog(p.key, "#d-log"); }
    $("#d-rec").onclick = () => { S.recNodes.add(n.name); $('#tabs button[data-tab="record"]').click(); };
    $("#d-thr").onclick = () => { S.wantPid = p ? (p.child_pids[p.child_pids.length - 1] || p.pid) : null; $('#tabs button[data-tab="threads"]').click(); };
    $("#d-ask").onclick = () => askClaude(`Tell me about node ${n.name}: what it does in this graph, and anything that looks wrong.`);
    $$("button[data-tr]", d).forEach((b) => b.onclick = async () => {
      b.disabled = true;
      const r = await act(() => api("/api/lifecycle", { node: n.name, id: +b.dataset.tr }));
      if (r) toast(r.success ? `${b.textContent}: done` : `${b.textContent}: failed`, !r.success);
      loadLifecycle(n.name);
    });
  } else if (S.sel.topic) {
    const t = S.graph.topics.find((x) => x.name === S.sel.topic);
    if (!t) { d.innerHTML = `<div class="empty">${esc(S.sel.topic)} is gone.</div>`; return; }
    if (d.dataset.for === t.name) { const r = $("#d-rate"); if (r) r.textContent = `${fmtHz(t.hz)} Hz · ${t.bw == null ? "?" : fmtBytes(t.bw) + "/s"}`; return; }
    d.dataset.for = t.name;
    d.innerHTML = `
      <div class="card-h"><span class="mono">${esc(t.name)}</span></div>
      <div class="dim">${esc(t.types.join(", "))}</div>
      <div class="row"><b id="d-rate">${fmtHz(t.hz)} Hz · ${t.bw == null ? "?" : fmtBytes(t.bw) + "/s"}</b>
        <div class="spacer"></div><button id="echo-pause">Pause</button><button id="d-rec">Record</button></div>
      <div class="sect">Publishers</div><div class="mono small">${t.pubs.map(esc).join("<br>") || "none"}</div>
      <div class="sect">Subscribers</div><div class="mono small">${t.subs.map(esc).join("<br>") || "none"}</div>
      <div class="sect">Live message <span id="echo-count"></span></div>
      <pre id="echo-box">waiting for messages…</pre>`;
    $("#echo-pause").onclick = (e) => { echoPaused = !echoPaused; e.target.textContent = echoPaused ? "Resume" : "Pause"; };
    $("#d-rec").onclick = () => { S.recTopics.add(t.name); $('#tabs button[data-tab="record"]').click(); };
  }
}
const sigOf = (n) => [n.pubs.length, n.subs.length, n.services.length, !!nodeProc(n.name), S.lc?.node === n.name ? S.lc.state : ""].join("|");
async function loadLog(key, sel) {
  const r = await act(() => api(`/api/proc/log?key=${encodeURIComponent(key)}`));
  const el = $(sel); if (el && r) { el.textContent = r.log.slice(-200).join("\n"); el.scrollTop = el.scrollHeight; }
}

// ------------------------------------------------------------------ monitor: start/stop processes
$("#launch-filter").oninput = () => renderLaunch();
function renderLaunch() {
  const f = $("#launch-filter").value.toLowerCase();
  const items = S.launchables.filter((i) => (i.package + "/" + i.name).toLowerCase().includes(f));
  $("#launch-list").innerHTML = items.map((i) => `<li data-id="${esc(i.id)}">
      <span class="tag">${i.kind === "launch" ? "launch" : "node"}</span>
      <span class="grow" title="${esc(i.package + "/" + i.name)}">${esc(i.package)}/<b>${esc(i.name)}</b></span>
      <button class="small">Start</button></li>`).join("") ||
    `<li class="muted small">${S.demo ? "" : "No executables found. Build and source your workspace (install/setup.bash) before opening the dashboard."}</li>`;
  $$("#launch-list li[data-id] button").forEach((b) => b.onclick = async () => {
    const id = b.closest("li").dataset.id;
    b.disabled = true;
    await act(() => api("/api/proc/start", { id }), "started " + id.split(":").slice(1).join("/"));
    b.disabled = false;
  });
}
function renderProcs() {
  const ul = $("#proc-list");
  const sig = JSON.stringify(S.procs.map((p) => [p.key, p.running, p.nodes]));
  if (ul.dataset.sig === sig) return; ul.dataset.sig = sig;
  ul.innerHTML = S.procs.map((p) => `<li data-key="${esc(p.key)}">
      <span class="tag ${p.running ? "run" : "dead"}">${p.running ? "running" : "exit " + p.returncode}</span>
      <span class="grow" title="${esc(p.cmd)}">${esc(p.label)}</span>
      ${p.running ? `<button class="small danger" data-a="stop">Stop</button>` : `<button class="small" data-a="forget">✕</button>`}
      <button class="small ghost" data-a="log">Log</button></li>`).join("") || `<li class="muted small">nothing started yet</li>`;
  $$("#proc-list button").forEach((b) => b.onclick = async () => {
    const key = b.closest("li").dataset.key;
    if (b.dataset.a === "stop") await act(() => api("/api/proc/stop", { key }), "stopping…");
    if (b.dataset.a === "forget") await act(() => api("/api/proc/forget", { key }));
    if (b.dataset.a === "log") { modal("Log: " + key.split("#")[0], `<pre class="log" id="m-log" style="max-height:60vh"></pre>`); loadLog(key, "#m-log"); }
  });
}

// ------------------------------------------------------------------ threads
$$("#thread-mode button").forEach((b) => b.onclick = () => {
  S.threadMode = b.dataset.mode;
  $$("#thread-mode button").forEach((x) => x.classList.toggle("active", x === b));
  $("#trace-pane").classList.toggle("hidden", S.threadMode !== "trace");
  $("#proc-pane").classList.toggle("hidden", S.threadMode !== "proc");
  if (S.threadMode === "proc") refreshProcSelect();
  drawTimelines();
});
$("#trace-start").onclick = async () => {
  $("#trace-start").disabled = true;
  const r = await act(() => api("/api/trace/start", {}), "tracing started. Now start or restart your nodes.");
  if (r) S.trace = r; renderTraceStatus();
};
$("#trace-stop").onclick = async () => {
  $("#trace-stop").disabled = true;
  const r = await act(() => api("/api/trace/stop", {}), "tracing stopped");
  if (r) { S.trace = r; const t = await api("/api/trace"); S.analysis = t.analysis; renderTrace(); }
  renderTraceStatus();
};
$("#trace-ask").onclick = () => askClaude("Look at the thread tracking results. Which executor and callback-group setup do my nodes have, which callbacks are slow or blocking, and what should I change?");
$("#proc-ask").onclick = () => askClaude("Look at the thread states of the selected process. What are its threads doing, is anything blocked or saturated, and what would you change?");

function renderTraceStatus() {
  const t = S.trace || {}, av = S.traceAvail || {};
  $("#trace-start").disabled = !!t.active || av.available === false;
  $("#trace-stop").disabled = !t.active;
  $("#trace-status").textContent = t.active ? `tracing… ${t.elapsed ?? ""} s, ${t.events} events read` :
    t.events ? `last trace: ${t.events} events${t.path ? " in " + t.path : ""}` : av.available === false ? "ros2_tracing not available" : "idle";
  const probs = (av.problems || []).map((p) => `<div class="problem">${esc(p.split("\n")[0])}<pre>${esc(p.split("\n").slice(1).join("\n"))}</pre></div>`).join("");
  const err = t.error ? `<div class="problem">${esc(t.error)}</div>` : "";
  const html = probs + err + (av.available === false ? `<div class="muted small">Meanwhile, the <b>Thread states (/proc)</b> view works without tracing.</div>` : "");
  if ($("#trace-problems").dataset.h !== html) { $("#trace-problems").innerHTML = html; $("#trace-problems").dataset.h = html; }
}

const PALETTE = ["#4f9cf7", "#3fb97f", "#e0a83a", "#c86bd6", "#f07c5a", "#4fc9c9", "#9aa7ff", "#d6c45a", "#ff8fb1", "#7fd36b"];
const cbColor = (id) => id === -2 ? "#3a4350" : id < 0 ? "#888" : PALETTE[id % PALETTE.length];

function renderTrace() {
  const a = S.analysis;
  if (!a) { $("#trace-procs").innerHTML = ""; $("#cb-table").innerHTML = ""; drawTimelines(); return; }
  $("#trace-warnings").innerHTML = a.warnings.map((w) => `<div class="warn-box ${w.level === "info" ? "info" : ""}">${esc(w.text)}</div>`).join("");
  $("#trace-procs").innerHTML = a.processes.map((p) => `<div class="card">
      <div class="card-h">${esc(p.procname || "pid " + p.pid)} <span class="muted small">pid ${p.pid}</span></div>
      <div class="kv">
        <div>Nodes</div><div class="mono">${p.nodes.map(esc).join(", ") || "?"}</div>
        <div>Executor</div><div>${esc(p.executor)}</div>
        <div>Threads</div><div>${p.callback_threads.length} run callbacks${Object.keys(p.thread_busy).length ? ": " +
          Object.entries(p.thread_busy).map(([t, b]) => `${t} busy ${b}%`).join(", ") : ""}</div>
        ${p.groups.map((g) => `<div>Groups <span class="small">(inferred)</span></div><div><span class="mono">${esc(g.node)}</span>: ${esc(g.groups)}</div>`).join("")}
      </div></div>`).join("") || `<div class="muted">No ROS processes in the trace yet.</div>`;
  const rows = [...a.callbacks].sort((x, y) => y.total_ms - x.total_ms);
  $("#cb-table").innerHTML = `<thead><tr><th></th><th>Node</th><th>Kind</th><th>Callback</th><th>Count</th><th>Hz</th>
      <th>Mean</th><th>p95</th><th>Max</th><th>Total</th><th>Threads</th></tr></thead><tbody>` +
    rows.map((c) => `<tr><td><span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:${cbColor(c.id)}"></span></td>
      <td class="mono">${esc(c.node || "?")}</td><td>${esc(c.kind)}</td>
      <td class="mono" title="${esc(c.symbol || "")}">${esc(c.name)}</td><td class="num">${c.count}</td><td class="num">${c.hz}</td>
      <td class="num">${fmtUs(c.mean_us)}</td><td class="num">${fmtUs(c.p95_us)}</td>
      <td class="num ${c.period_ms && c.max_us / 1000 > c.period_ms ? "hz0" : ""}">${fmtUs(c.max_us)}</td>
      <td class="num">${c.total_ms.toFixed(1)} ms</td><td class="dim">${c.threads.join(", ")}</td></tr>`).join("") + "</tbody>";
  TL.trace.setData(traceTimeline(a));
}

function traceTimeline(a) {
  const tl = a.timeline;
  const cbs = Object.fromEntries(a.callbacks.map((c) => [c.id, c]));
  return {
    rows: tl.rows.map((r) => r.label), t1: tl.t_end,
    bars: tl.bars.map(([row, s, e, id]) => ({ row, s, e, color: cbColor(id), thin: id === -2,
      tip: id === -2 ? `waiting for work\n${fmtUs((e - s) * 1e6)}` :
        `${cbs[id]?.node || ""} ${cbs[id]?.name || "callback"}\n${cbs[id]?.symbol || ""}\nran ${fmtUs((e - s) * 1e6)} at t=${s.toFixed(4)} s` })),
  };
}

// /proc thread view
async function refreshProcSelect() {
  const r = await act(() => api("/api/ros_processes"));
  if (!r) return;
  const sel = $("#proc-select"), cur = S.wantPid || +sel.value;
  const ours = S.procs.filter((p) => p.running).flatMap((p) => [p.pid, ...p.child_pids]);
  sel.innerHTML = r.processes.map((p) => `<option value="${p.pid}">${p.pid} · ${esc(p.node_hint || p.comm)}${ours.includes(p.pid) ? " (ours)" : ""} · ${esc(p.cmdline.slice(0, 60))}</option>`).join("")
    || `<option value="">no ROS processes found</option>`;
  if (cur && r.processes.some((p) => p.pid === cur)) sel.value = cur;
  S.wantPid = null;
}
$("#proc-refresh").onclick = refreshProcSelect;
$("#proc-select").onchange = () => { S.focus = { pid: +$("#proc-select").value }; pollThreads(true); };

async function pollThreads(force) {
  if (!$("#tab-threads").classList.contains("active") || S.threadMode !== "proc") return;
  if (!$("#proc-live").checked && !force) return;
  const pid = +$("#proc-select").value;
  if (!pid) return;
  S.focus = { pid };
  let snap;
  try { snap = await api(`/api/threads?pid=${pid}`); } catch (e) { $("#proc-summary").textContent = e.message; return; }
  $("#proc-summary").textContent = `${snap.threads.length} threads${snap.alive ? "" : " (process ended)"}`;
  $("#thr-table").innerHTML = `<thead><tr><th>TID</th><th>Name</th><th>CPU</th><th>Running</th><th>Blocked (I/O)</th></tr></thead><tbody>` +
    snap.threads.map((t) => `<tr><td class="num">${t.tid}</td><td class="mono">${esc(t.name)}</td><td class="num">${t.cpu}%</td>
      <td class="num">${t.running_pct}%</td><td class="num ${t.blocked_pct > 5 ? "hz0" : ""}">${t.blocked_pct}%</td></tr>`).join("") + "</tbody>";
  const t0 = snap.t0 || 0;
  const col = { R: "#3fb97f", S: "#3a4350", D: "#e5534b" };
  TL.proc.setData({
    rows: snap.threads.map((t) => `${t.tid} ${t.name}`), t1: (snap.t1 || t0) - t0, keepView: true,
    bars: snap.threads.flatMap((t, row) => t.bars.filter((b) => b[2] !== "S" || true).map(([s, e, st]) => ({
      row, s: s - t0, e: e - t0, color: col[st] || "#888", thin: st !== "R" && st !== "D",
      tip: `${t.name} (${t.tid})\n${{ R: "running", S: "sleeping / waiting", D: "blocked in I/O" }[st] || st} for ${fmtUs((e - s) * 1e6)}` }))),
  });
}

// ------------------------------------------------------------------ timeline canvas
class Timeline {
  constructor(canvas) {
    this.c = canvas; this.data = { rows: [], bars: [], t1: 1 }; this.v0 = 0; this.v1 = 1; this.fitted = false;
    canvas.addEventListener("wheel", (e) => { e.preventDefault(); const x = this.tAt(e.offsetX), k = e.deltaY > 0 ? 1.25 : 0.8;
      this.v0 = x - (x - this.v0) * k; this.v1 = x + (this.v1 - x) * k; this.user = true; this.draw(); }, { passive: false });
    let drag = null;
    canvas.addEventListener("mousedown", (e) => drag = { x: e.offsetX, v0: this.v0, v1: this.v1 });
    window.addEventListener("mouseup", () => drag = null);
    canvas.addEventListener("mousemove", (e) => {
      if (drag) { const dt = (e.offsetX - drag.x) / this.plotW() * (drag.v1 - drag.v0); this.v0 = drag.v0 - dt; this.v1 = drag.v1 - dt; this.user = true; this.draw(); }
      this.hover(e);
    });
    canvas.addEventListener("mouseleave", () => $("#tooltip").classList.add("hidden"));
    canvas.addEventListener("dblclick", () => this.fit());
  }
  labelW() { return 190; }
  plotW() { return this.c.clientWidth - this.labelW() - 10; }
  tAt(x) { return this.v0 + (x - this.labelW()) / this.plotW() * (this.v1 - this.v0); }
  xAt(t) { return this.labelW() + (t - this.v0) / (this.v1 - this.v0) * this.plotW(); }
  setData(d) {
    this.data = d;
    const rowsH = Math.max(120, 30 + d.rows.length * 24);
    this.c.style.height = Math.min(rowsH, 600) + "px";
    if (!this.user || !this.fitted) this.fit(true); else this.draw();
  }
  fit(silent) { const t1 = Math.max(this.data.t1 || 0, 1e-3); this.v0 = 0; this.v1 = t1; this.fitted = true; if (!silent) this.user = false; this.draw(); }
  draw() {
    const c = this.c, dpr = window.devicePixelRatio || 1;
    if (!c.clientWidth) return;
    c.width = c.clientWidth * dpr; c.height = c.clientHeight * dpr;
    const g = c.getContext("2d"); g.scale(dpr, dpr);
    const W = c.clientWidth, H = c.clientHeight, L = this.labelW(), rh = 24, top = 22;
    g.fillStyle = "#11151a"; g.fillRect(0, 0, W, H);
    g.font = "11px ui-monospace, Menlo, monospace"; g.textBaseline = "middle";
    // axis
    const span = this.v1 - this.v0, step = niceStep(span / 8);
    g.strokeStyle = "#232a33"; g.fillStyle = "#8b96a5";
    for (let t = Math.ceil(this.v0 / step) * step; t <= this.v1; t += step) {
      const x = this.xAt(t); g.beginPath(); g.moveTo(x, top - 4); g.lineTo(x, H); g.stroke();
      g.fillText(fmtT(t, step), x + 3, 10);
    }
    this.data.rows.forEach((r, i) => {
      const y = top + i * rh;
      g.fillStyle = i % 2 ? "#141920" : "#12161c"; g.fillRect(L, y, W - L, rh);
      g.fillStyle = "#c5ced8"; g.fillText(r.length > 26 ? r.slice(0, 25) + "…" : r, 6, y + rh / 2);
    });
    g.save(); g.beginPath(); g.rect(L, 0, W - L, H); g.clip();
    this.hit = [];
    for (const b of this.data.bars) {
      if (b.e < this.v0 || b.s > this.v1) continue;
      const x0 = this.xAt(b.s), x1 = Math.max(this.xAt(b.e), x0 + 1), y = top + b.row * rh;
      const h = b.thin ? 6 : rh - 6, yy = b.thin ? y + rh / 2 - 3 : y + 3;
      g.fillStyle = b.color; g.fillRect(x0, yy, x1 - x0, h);
      if (x1 - x0 >= 2 || this.hit.length < 20000) this.hit.push([x0, x1, yy, yy + h, b]);
    }
    g.restore();
    if (!this.data.rows.length) { g.fillStyle = "#8b96a5"; g.fillText("no data yet", L + 10, 40); }
  }
  hover(e) {
    const tt = $("#tooltip"), x = e.offsetX, y = e.offsetY;
    const h = (this.hit || []).findLast?.((q) => x >= q[0] - 1 && x <= q[1] + 1 && y >= q[2] && y <= q[3]);
    if (!h) { tt.classList.add("hidden"); return; }
    tt.textContent = h[4].tip; tt.classList.remove("hidden");
    tt.style.left = e.clientX + 14 + "px"; tt.style.top = e.clientY + 10 + "px";
  }
}
function niceStep(x) { const p = Math.pow(10, Math.floor(Math.log10(x || 1e-3))); const m = x / p; return (m < 1.5 ? 1 : m < 3.5 ? 2 : m < 7.5 ? 5 : 10) * p; }
function fmtT(t, step) { return step >= 1 ? t.toFixed(0) + " s" : step >= 0.001 ? (t * 1000).toFixed(step >= 0.01 ? 0 : 1) + " ms" : (t * 1e6).toFixed(0) + " µs"; }
const TL = { trace: new Timeline($("#tl-trace")), proc: new Timeline($("#tl-proc")) };
$("#tl-trace-fit").onclick = () => TL.trace.fit();
function drawTimelines() { requestAnimationFrame(() => { TL.trace.draw(); TL.proc.draw(); }); }
window.addEventListener("resize", drawTimelines);

// ------------------------------------------------------------------ record
$("#rec-node-filter").oninput = () => renderRecord();
$("#rec-topic-filter").oninput = () => renderRecord();
$("#rec-include-subs").onchange = () => renderRecord();
function nodeTopics(n) {
  const inc = $("#rec-include-subs").checked;
  return [...new Set([...n.pubs, ...(inc ? n.subs : [])].map((t) => t.name).filter((t) => !["/rosout", "/parameter_events"].includes(t)))].sort();
}
function renderRecord(fromTick) {
  const f = $("#rec-node-filter").value.toLowerCase(), tf = $("#rec-topic-filter").value.toLowerCase();
  const nodes = S.graph.nodes.filter(visible).filter((n) => n.name.toLowerCase().includes(f) && n.name !== "/rosbag2_recorder");
  const sigN = JSON.stringify([nodes.map((n) => [n.name, nodeTopics(n)]), [...S.recNodes]]);
  if (!fromTick || $("#rec-nodes").dataset.sig !== sigN) {
    $("#rec-nodes").dataset.sig = sigN;
    $("#rec-nodes").innerHTML = nodes.map((n) => { const ts = nodeTopics(n); return `<li><label class="grow">
      <input type="checkbox" data-node="${esc(n.name)}" ${S.recNodes.has(n.name) ? "checked" : ""}> <span class="mono">${esc(n.name)}</span></label>
      <span class="tag">${ts.length} topics</span></li>${S.recNodes.has(n.name) ? `<li class="sub-topics">${ts.map(esc).join("<br>") || "no topics"}</li>` : ""}`; }).join("");
    $$("#rec-nodes input").forEach((i) => i.onchange = () => { i.checked ? S.recNodes.add(i.dataset.node) : S.recNodes.delete(i.dataset.node); renderRecord(); });
  }
  const topics = S.graph.topics.filter(visible).filter((t) => t.name.toLowerCase().includes(tf));
  const sigT = JSON.stringify([topics.map((t) => t.name), [...S.recTopics]]);
  if (!fromTick || $("#rec-topics").dataset.sig !== sigT) {
    $("#rec-topics").dataset.sig = sigT;
    $("#rec-topics").innerHTML = topics.map((t) => `<li><label class="grow"><input type="checkbox" data-topic="${esc(t.name)}" ${S.recTopics.has(t.name) ? "checked" : ""}>
      <span class="mono">${esc(t.name)}</span></label><span class="dim">${fmtHz(t.hz)} Hz</span></li>`).join("");
    $$("#rec-topics input").forEach((i) => i.onchange = () => { i.checked ? S.recTopics.add(i.dataset.topic) : S.recTopics.delete(i.dataset.topic); renderRecord(); });
  }
  // preview of the final topic list
  const all = new Set(S.recTopics);
  for (const nn of S.recNodes) { const n = S.graph.nodes.find((x) => x.name === nn); if (n) nodeTopics(n).forEach((t) => all.add(t)); }
  const bw = [...all].reduce((s, t) => s + (S.graph.topics.find((x) => x.name === t)?.bw || 0), 0);
  $("#rec-preview").innerHTML = all.size ? `Will record <b>${all.size}</b> topics (~${fmtBytes(bw)}/s): <span class="mono">${[...all].sort().map(esc).join(", ")}</span>` : "Tick nodes or topics to record.";
  $("#rec-start").disabled = !all.size || S.recorder.recording;
}
$("#rec-start").onclick = async () => {
  const r = await act(() => api("/api/record/start", { name: $("#rec-name").value, nodes: [...S.recNodes], topics: [...S.recTopics],
    include_subs: $("#rec-include-subs").checked }), "recording");
  if (r) { S.recorder = r; renderRecStatus(); }
};
$("#rec-pause").onclick = async () => {
  const r = await act(() => api(S.recorder.paused ? "/api/record/resume" : "/api/record/pause", {}));
  if (r) { S.recorder = r; renderRecStatus(); }
};
$("#rec-stop").onclick = async () => {
  const r = await act(() => api("/api/record/stop", {}), "recording saved");
  if (r) { S.recorder = r; renderRecStatus(); const l = await api("/api/recordings"); S.recordings = l.recordings; renderRecordings(); }
};
function renderRecStatus() {
  const r = S.recorder || {};
  $("#rec-pause").disabled = !r.recording; $("#rec-stop").disabled = !r.recording;
  $("#rec-pause").textContent = r.paused ? "Resume" : "Pause";
  if (!r.recording && $("#tab-record").classList.contains("active")) $("#rec-start").disabled = !($("#rec-preview b"));
  if (r.recording) $("#rec-start").disabled = true;
  $("#rec-status").innerHTML = !r.recording && !r.error ? "" : `
    <div class="kv" style="margin-top:8px">
      <div>State</div><div>${r.paused ? "paused" + (r.pause_mode === "split" ? " (Humble: next part starts on resume)" : "") : r.recording ? "<b style='color:var(--bad)'>recording</b>" : "stopped"}</div>
      <div>Time</div><div>${r.elapsed ?? "-"} s</div><div>Size</div><div>${fmtBytes(r.size)}</div>
      <div>Part</div><div>${r.part}</div><div>Folder</div><div class="mono small">${esc(r.folder || "")}</div>
    </div>${r.error ? `<div class="problem">${esc(r.error)}</div>` : ""}
    <details><summary class="small muted">recorder log</summary><pre class="log">${esc((r.log || []).join("\n"))}</pre></details>`;
}
function renderRecordings() {
  $("#rec-dir").textContent = S.config.recordings_dir || "";
  $("#rec-list").innerHTML = (S.recordings || []).map((r) => `<li title="${esc(r.path)}"><span class="grow"><b>${esc(r.name)}</b><br>
    <span class="dim">${fmtBytes(r.size)} · ${r.parts.length} part(s) · ${r.topics.length} topics</span></span></li>`).join("") || `<li class="muted small">none yet</li>`;
}

// ------------------------------------------------------------------ chat
function md(text) {
  // tiny markdown: code fences, inline code, bold, headings, lists, paragraphs
  const parts = text.split(/```(\w*)\n?([\s\S]*?)(?:```|$)/g);
  let out = "";
  for (let i = 0; i < parts.length; i++) {
    if (i % 3 === 0) {
      out += esc(parts[i]).split(/\n{2,}/).map((p) => {
        p = p.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>").replace(/^#{1,4} (.*)$/gm, "<b>$1</b>");
        if (/^\s*([-*]|\d+\.) /m.test(p)) {
          const lines = p.split("\n"); let h = "", inL = false;
          for (const l of lines) { const m = l.match(/^\s*(?:[-*]|\d+\.) (.*)/); if (m) { if (!inL) { h += "<ul>"; inL = true; } h += `<li>${m[1]}</li>`; } else { if (inL) { h += "</ul>"; inL = false; } h += l + "<br>"; } }
          return h + (inL ? "</ul>" : "");
        }
        return p.trim() ? `<p>${p.replace(/\n/g, "<br>")}</p>` : "";
      }).join("");
    } else if (i % 3 === 2) out += `<pre><code>${esc(parts[i])}</code></pre>`;
  }
  return out;
}
function addMsg(role, html) {
  const log = $("#chat-log"); const d = document.createElement("div");
  d.className = "msg " + role; d.innerHTML = html; log.appendChild(d); log.scrollTop = log.scrollHeight; return d;
}
async function sendChat(text) {
  if (!text.trim()) return;
  if (!S.chatId) S.chatId = (await api("/api/chat/new", {})).id;
  addMsg("user", esc(text));
  const box = addMsg("assistant", `<span class="muted">thinking…</span>`);
  $("#chat-send").disabled = true;
  let acc = "";
  try {
    const r = await fetch("/api/chat", { method: "POST", headers: { "X-Token": TOKEN, "Content-Type": "application/json" },
      body: JSON.stringify({ id: S.chatId, text, focus: S.focus }) });
    if (!r.ok) throw new Error((await r.json()).error);
    const reader = r.body.getReader(), dec = new TextDecoder(); let buf = "";
    for (;;) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
        const ev = (chunk.match(/^event: (.*)$/m) || [])[1], data = JSON.parse((chunk.match(/^data: (.*)$/m) || [])[1] || "null");
        if (ev === "text") { acc += data; box.innerHTML = md(acc); $("#chat-log").scrollTop = 1e9; }
        else if (ev === "error") { addMsg("error", esc(data)); if (/key|credential/i.test(data)) openSettings(); }
        else if (ev === "done") box.insertAdjacentHTML("beforeend", `<div class="meta">${esc(data.model)} · ${data.input_tokens} in / ${data.output_tokens} out tokens</div>`);
      }
    }
    if (!acc) box.remove();
  } catch (e) { box.remove(); addMsg("error", esc(e.message)); }
  $("#chat-send").disabled = false;
}
function askClaude(q) { $("#chat").classList.remove("closed"); $("#chat-input").value = q; $("#chat-input").focus(); }
$("#chat-form").onsubmit = (e) => { e.preventDefault(); const v = $("#chat-input").value; $("#chat-input").value = ""; sendChat(v); };
$("#chat-input").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#chat-form").requestSubmit(); } };
$("#chat-new").onclick = () => { S.chatId = null; $("#chat-log").innerHTML = ""; addMsg("assistant", `<span class="muted">New chat.</span>`); };
$("#chat-ctx").onclick = async () => {
  const r = await act(() => api(`/api/chat/context?focus=${encodeURIComponent(JSON.stringify(S.focus))}`));
  if (r) modal("What Claude sees with your next message", `<div class="muted small">This snapshot is attached to each message you send. Nothing is sent until you press Send.</div><pre style="max-height:65vh">${esc(r.context)}</pre>`);
};

// ------------------------------------------------------------------ settings + modal
function modal(title, html) { $("#modal-title").textContent = title; $("#modal-body").innerHTML = html; $("#modal").classList.remove("hidden"); }
$("#modal-close").onclick = () => $("#modal").classList.add("hidden");
$("#modal").onclick = (e) => { if (e.target.id === "modal") $("#modal").classList.add("hidden"); };
function openSettings() {
  const c = S.config;
  modal("Settings", `<div class="form-grid">
    <label>Anthropic API key</label><div><input id="s-key" type="password" placeholder="${c.has_api_key ? "saved " + esc(c.api_key_hint) + " (leave empty to keep)" : c.env_api_key ? "using ANTHROPIC_API_KEY from environment" : "sk-ant-…"}">
      <div class="dim">Stored in ${esc(c.config_path)} (only you can read it). Get a key at console.anthropic.com.
      ${c.has_api_key ? `<button class="small ghost" id="s-clear">Remove saved key</button>` : ""}</div></div>
    <label>Model</label><input id="s-model" value="${esc(c.model)}">
    <label>Effort</label><select id="s-effort">${["low", "medium", "high", "xhigh", "max"].map((e) => `<option ${e === c.effort ? "selected" : ""}>${e}</option>`).join("")}</select>
    <label>Recordings folder</label><input id="s-rec" value="${esc(c.recordings_dir)}">
    <label>Measure topic rates</label><label><input type="checkbox" id="s-rates" ${c.measure_rates ? "checked" : ""}> subscribe to every topic to show Hz (turn off on very large systems)</label>
  </div><div class="row" style="margin-top:12px"><div class="spacer"></div><button class="primary" id="s-save">Save</button></div>
  <div class="dim">Recordings folder changes apply after restarting the dashboard.</div>`);
  $("#s-save").onclick = async () => {
    const r = await act(() => api("/api/config", { anthropic_api_key: $("#s-key").value.trim(), model: $("#s-model").value.trim(),
      effort: $("#s-effort").value, recordings_dir: $("#s-rec").value.trim(), measure_rates: $("#s-rates").checked }), "saved");
    if (r) { S.config = r; $("#chat-model").textContent = r.model; $("#modal").classList.add("hidden"); }
  };
  const cl = $("#s-clear"); if (cl) cl.onclick = async () => { const r = await act(() => api("/api/config", { clear_api_key: true }), "key removed"); if (r) { S.config = r; openSettings(); } };
}
$("#btn-settings").onclick = openSettings;

init().catch((e) => toast("Could not load: " + e.message, true));
