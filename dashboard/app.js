// SentinelOps dashboard: draws live state from the backend's WebSocket events (CONTRACTS.md section 6).
const SERVICES = ["login", "orders", "payments"];
const POS = { orders: [320, 72], login: [150, 252], payments: [490, 252] };
const EDGES = [["orders", "login"], ["orders", "payments"]];
const HISTORY_POINTS = 60;

const state = {
  services: Object.fromEntries(SERVICES.map((s) => [s, { status: "green", version: "", err: [], lat: [], last: null }])),
  selected: "payments",
  incidents: {},          // alert_id -> <li>
  timer: null,            // { start, service }
  active: 0,
};

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const clock = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour12: false }) : "");

// ---------------- service map ----------------
function drawMap() {
  const svg = $("map");
  const edges = EDGES.map(([a, b]) => {
    const [x1, y1] = POS[a], [x2, y2] = POS[b];
    const hot = state.services[b].status !== "green";
    return `<path class="edge ${hot ? "hot" : ""}" d="M${x1} ${y1 + 43} C${x1} ${y1 + 110}, ${x2} ${y2 - 110}, ${x2} ${y2 - 43}" marker-end="url(#arrow)"/>`;
  }).join("");
  const nodes = SERVICES.map((name) => {
    const s = state.services[name], [x, y] = POS[name];
    const m = s.last;
    const detail = !m ? "waiting…" : m.error_rate === null ? "DOWN" :
      `${(m.error_rate * 100).toFixed(1)}% err · ${Math.round(m.latency_ms)} ms`;
    return `<g class="node ${s.status}" transform="translate(${x - 100} ${y - 43})">
      <rect class="${s.status === "red" ? "pulse" : ""}" width="200" height="86" rx="14"/>
      <circle class="dot" cx="22" cy="26" r="6"/>
      <text class="name" x="38" y="32">${name}</text>
      <text class="meta" x="178" y="31" text-anchor="end">${esc(s.version)}</text>
      <text class="meta" x="22" y="64">${esc(detail)}</text>
    </g>`;
  }).join("");
  svg.innerHTML = `<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="#3a4a5e"/></marker></defs>${edges}${nodes}`;
}

function spark(values, max, cls) {
  if (values.length < 2) return "";
  const w = 200, h = 34;
  const pts = values.map((v, i) => `${(i / (HISTORY_POINTS - 1)) * w},${h - 2 - Math.min(1, (v ?? 0) / max) * (h - 4)}`);
  return `<path class="${cls}" d="M${pts.join("L")}"/>`;
}

function drawMetrics() {
  $("metrics").innerHTML = SERVICES.map((name) => {
    const s = state.services[name], m = s.last;
    const err = m && m.error_rate !== null ? `${(m.error_rate * 100).toFixed(1)}%` : "--";
    const lat = m && m.latency_ms !== null ? `${Math.round(m.latency_ms)} ms` : "--";
    const rps = m ? m.request_count : "--";
    return `<div class="metric ${s.status}">
      <h3>${name}<small>${rps} req/s</small></h3>
      <div class="nums"><span>errors <b>${err}</b></span><span>latency <b>${lat}</b></span></div>
      <svg class="spark" viewBox="0 0 200 34" preserveAspectRatio="none">${spark(s.lat, 1800, "lat")}${spark(s.err.map((e) => e ?? 1), 0.6, "err")}</svg>
    </div>`;
  }).join("");
}

// ---------------- hero + timer ----------------
function hero(stateName, title, sub) {
  $("hero").dataset.state = stateName;
  $("hero-title").textContent = title;
  if (sub !== undefined) $("hero-sub").textContent = sub;
}

function startTimer(service) {
  if (state.timer && state.timer.service === service) return;
  state.timer = { start: performance.now(), service };
  $("timer").classList.remove("done");
  $("timer-label").textContent = `Time to heal · ${service}`;
}

function stopTimer(seconds) {
  state.timer = null;
  $("timer").innerHTML = `${Number(seconds).toFixed(1)}<span>s</span>`;
  $("timer").classList.add("done");
}

setInterval(() => {
  if (!state.timer) return;
  const s = (performance.now() - state.timer.start) / 1000;
  $("timer").innerHTML = `${s.toFixed(1)}<span>s</span>`;
}, 100);

// ---------------- agent feed ----------------
const STEP_TITLES = {
  alert_received: "Alert", gather_evidence: "Evidence", historical_search: "Past incidents",
  llm_reasoning: "LLM", decision: "Decision", pending_approval: "Waiting for approval",
  started: "Fixing", success: "Fix applied", failed: "Failed", recovered: "Recovered",
};
const STEP_ICONS = { alert_received: "!", gather_evidence: "1", historical_search: "2", llm_reasoning: "AI",
  decision: "3", pending_approval: "?", started: "4", success: "✓", failed: "✕", recovered: "✓" };

function incidentEl(ev) {
  let el = state.incidents[ev.alert_id];
  if (!el) {
    const feed = $("feed");
    feed.querySelector(".empty")?.remove();
    el = document.createElement("li");
    el.className = "incident";
    el.innerHTML = `<div class="incident-head">${esc(ev.service_id)} incident<span>${esc(ev.alert_id)} · ${clock(ev.time)}</span></div>`;
    feed.prepend(el);
    state.incidents[ev.alert_id] = el;
    while (feed.children.length > 8) feed.lastElementChild.remove();
  }
  return el;
}

function addStep(ev, key, message) {
  const row = document.createElement("div");
  row.className = `step ${key}`;
  row.innerHTML = `<div class="ic">${STEP_ICONS[key] ?? "·"}</div>
    <div><div class="t">${STEP_TITLES[key] ?? esc(key)}</div><div class="m">${esc(message)}</div></div>`;
  incidentEl(ev).appendChild(row);
}

function showApproval(pending) {
  const box = $("approval");
  if (!pending) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="approval"><p><b>Approval needed:</b> ${esc(pending.message)}</p>
    <div class="row"><button class="yes" data-id="${esc(pending.alert_id)}">Approve fix</button>
    <button class="no" data-id="${esc(pending.alert_id)}">Reject</button></div></div>`;
  box.querySelector(".yes").onclick = () => fetch(`/approve/${pending.alert_id}`, { method: "POST" }).then(() => showApproval(null));
  box.querySelector(".no").onclick = () => fetch(`/reject/${pending.alert_id}`, { method: "POST" }).then(() => showApproval(null));
}

// ---------------- logs ----------------
function addLog(ev) {
  const filter = $("log-filter").value;
  const li = document.createElement("li");
  li.dataset.svc = ev.service_id;
  li.hidden = Boolean(filter && filter !== ev.service_id);
  li.innerHTML = `<span class="ts">${clock(ev.time)}</span><span class="svc">${esc(ev.service_id)}</span>
    <span class="${esc(ev.level)}">${esc(ev.level)}</span><span class="msg">${esc(ev.message)}</span>`;
  const list = $("logs");
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 30;
  list.appendChild(li);
  while (list.children.length > 300) list.firstElementChild.remove();
  if (atBottom) list.scrollTop = list.scrollHeight;
}
$("log-filter").onchange = () => {
  const f = $("log-filter").value;
  for (const li of $("logs").children) li.hidden = Boolean(f && li.dataset.svc !== f);
};

// ---------------- history ----------------
async function loadHistory() {
  const rows = await fetch("/api/incidents").then((r) => r.json());
  $("history").innerHTML = rows.length ? rows.map((r) => `<tr>
      <td class="num">${clock(r.started_at)}</td><td>${esc(r.service_id)}</td><td>${esc(r.failure_type)}</td>
      <td>${esc(r.root_cause)}</td><td>${esc(r.action)}${r.target_version ? " → " + esc(r.target_version) : ""}</td>
      <td class="num">${Math.round(r.confidence * 100)}%</td><td class="num">${esc(r.matched_incident ?? "–")}</td>
      <td class="num">${r.detect_s ?? "–"} s</td><td class="num">${r.recover_s ?? "–"} s</td>
      <td><span class="pill ${esc(r.status)}">${esc(r.status)}</span></td></tr>`).join("")
    : `<tr><td colspan="10" class="empty">No incidents yet</td></tr>`;
}

// ---------------- events ----------------
function handle(ev) {
  switch (ev.type) {
    case "metric": {
      const s = state.services[ev.service_id];
      s.last = ev; s.version = ev.version; s.status = ev.status;
      s.err.push(ev.error_rate); s.lat.push(ev.latency_ms);
      if (s.err.length > HISTORY_POINTS) { s.err.shift(); s.lat.shift(); }
      if (ev.service_id === "payments") { drawMap(); drawMetrics(); }   // redraw once per tick
      break;
    }
    case "status":
      state.services[ev.service_id].status = ev.status;
      drawMap();
      break;
    case "log":
      addLog(ev);
      break;
    case "agent_step":
      addStep(ev, ev.step, ev.message);
      if (ev.step === "alert_received") {
        state.active++;
        startTimer(ev.service_id);
        hero("incident", `Incident detected on ${ev.service_id}`, ev.message.split(": ").slice(1).join(": "));
      }
      if (ev.step === "decision") hero("incident", `Diagnosed ${ev.service_id}`, ev.message);
      break;
    case "action":
      addStep(ev, ev.status, ev.message);
      if (ev.status === "pending_approval") {
        hero("approval", `Waiting for approval on ${ev.service_id}`, ev.message);
        showApproval(ev);
      }
      if (ev.status === "started") hero("healing", `Healing ${ev.service_id}…`, ev.message);
      if (ev.status === "failed") { hero("incident", `Could not heal ${ev.service_id}`, ev.message); state.timer = null; loadHistory(); }
      break;
    case "recovered":
      addStep(ev, "recovered", ev.message);
      state.active = Math.max(0, state.active - 1);
      stopTimer(ev.recover_s);
      hero("ok", `${ev.service_id} healed in ${Number(ev.recover_s).toFixed(1)} s ${ev.approved_by_human ? "after human approval" : "with no human action"}`, ev.message);
      loadHistory();
      break;
  }
}

// ---------------- chaos panel ----------------
for (const b of document.querySelectorAll("#svc-picker button")) {
  b.onclick = () => {
    state.selected = b.dataset.svc;
    for (const o of document.querySelectorAll("#svc-picker button")) {
      o.classList.toggle("on", o === b);
      o.setAttribute("aria-checked", o === b);
    }
  };
}
for (const b of document.querySelectorAll(".chaos")) {
  b.onclick = async () => {
    const svc = state.selected, failure = b.dataset.failure;
    const res = await fetch(`/chaos/${svc}/${failure}`, { method: "POST" }).then((r) => r.json());
    $("chaos-msg").textContent = res.ok ? `Injected ${failure} into ${svc} at ${clock(res.injected_at)}` : res.error;
    if (res.ok) { startTimer(svc); hero("incident", `${failure.replace("_", " ")} injected into ${svc}`, "Watching for the anomaly…"); }
  };
}
$("reset").onclick = async () => {
  const svc = state.selected;
  $("chaos-msg").textContent = `Resetting ${svc}…`;
  const res = await fetch(`/chaos/${svc}/recover`, { method: "POST" }).then((r) => r.json());
  $("chaos-msg").textContent = res.ok ? `${svc} reset and healthy` : res.error;
  state.timer = null; showApproval(null);
  hero("ok", "All systems healthy", "Break something with the chaos panel and watch the system heal itself.");
};

// ---------------- connection ----------------
async function loadState() {
  const s = await fetch("/api/state").then((r) => r.json());
  $("badge-agent").innerHTML = `Agent: <b>${s.agent_mode === "llm" ? "LLM · " + esc(s.model) : "Rule engine"}</b>`;
  const storage = { cassandra: "Cassandra 5.0", "cassandra-degraded": "Cassandra (degraded, using memory)", memory: "In-memory" };
  $("badge-storage").innerHTML = `Storage: <b>${storage[s.storage] ?? esc(s.storage)}</b>`;
  $("badge-kb").innerHTML = `Knowledge base: <b>${s.kb_size} incidents</b>`;
  for (const [name, info] of Object.entries(s.services)) {
    Object.assign(state.services[name], { status: info.status, version: info.version, last: info.last });
  }
  $("feed").innerHTML = `<li class="empty">Waiting for an incident…</li>`;
  $("logs").innerHTML = "";
  state.incidents = {};
  for (const ev of s.events) if (ev.type !== "status") handle(ev);
  state.timer = null;
  const p = s.pending.at(-1);
  if (p) showApproval({ alert_id: p.alert_id, message: p.decision.explanation });
  drawMap(); drawMetrics(); loadHistory();
}

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = () => { $("badge-conn").classList.add("live"); $("badge-conn").lastChild.textContent = "Live"; loadState(); };
  ws.onmessage = (m) => handle(JSON.parse(m.data));
  ws.onclose = () => {
    $("badge-conn").classList.remove("live"); $("badge-conn").lastChild.textContent = "Reconnecting";
    setTimeout(connect, 1500);
  };
}

drawMap(); drawMetrics(); connect();
setInterval(() => fetch("/api/state").then((r) => r.json()).then((s) => { $("badge-kb").innerHTML = `Knowledge base: <b>${s.kb_size} incidents</b>`; }).catch(() => {}), 10000);
