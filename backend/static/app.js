const NUM_BATTERIES = 20;

const grid = document.getElementById('battery-grid');
const connPill = document.getElementById('conn-pill');
const connLabel = document.getElementById('conn-label');
const lastUpdateEl = document.getElementById('last-update');
const edgeVersionLabel = document.getElementById('edge-version-label');
const otaLogBody = document.getElementById('ota-log-body');
const candidateNode = document.getElementById('node-candidate');
const pulseLayer = document.getElementById('pulse-layer');

// battery detail modal
const modalBackdrop = document.getElementById('battery-modal-backdrop');
const modalTitle = document.getElementById('modal-title');
const modalSoc = document.getElementById('modal-soc');
const modalStatus = document.getElementById('modal-status');
const modalClose = document.getElementById('modal-close');
const modalDisconnect = document.getElementById('modal-disconnect');
const modalConnect = document.getElementById('modal-connect');

// generic pipeline-node detail modal
const nodeModalBackdrop = document.getElementById('node-modal-backdrop');
const nodeModalTitle = document.getElementById('node-modal-title');
const nodeModalTabs = document.getElementById('node-modal-tabs');
const nodeModalBody = document.getElementById('node-modal-body');
const nodeModalClose = document.getElementById('node-modal-close');

let selectedBattery = null; // 1-based id of the battery shown in the battery modal

// ---- build the 20 battery cells once ----
for (let i = 0; i < NUM_BATTERIES; i++) {
  const cell = document.createElement('div');
  cell.className = 'battery-cell';
  cell.id = `cell-${i}`;
  cell.innerHTML = `
    <div class="battery-id">#${String(i + 1).padStart(2, '0')}</div>
    <div class="battery-shell"><div class="battery-fill" id="fill-${i}"></div></div>
    <div class="battery-pct" id="pct-${i}">--%</div>
  `;
  cell.addEventListener('click', () => openBatteryModal(i + 1));
  grid.appendChild(cell);
}

function levelClass(pct) {
  if (pct < 25) return 'low';
  if (pct < 55) return 'mid';
  return '';
}

function escapeHtml(str) {
  return String(str).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
}

function renderBatteries(values, connected) {
  values.forEach((v, i) => {
    const fill = document.getElementById(`fill-${i}`);
    const pct = document.getElementById(`pct-${i}`);
    const cell = document.getElementById(`cell-${i}`);
    if (!fill) return;
    const isConnected = connected ? connected[i] !== false : true;
    fill.style.height = `${Math.max(2, v)}%`;
    fill.className = `battery-fill ${levelClass(v)}`;
    pct.textContent = `${v.toFixed(1)}%`;
    cell.classList.toggle('disconnected', !isConnected);
  });

  if (selectedBattery !== null) {
    updateModalContent(selectedBattery, values, connected);
  }
  if (nodeModalBackdrop.classList.contains('open') && currentNodeType === 'server') {
    renderServerModalBody();
  }
}

// ============================================================
// Battery detail modal (unchanged behaviour)
// ============================================================
function openBatteryModal(batteryId) {
  selectedBattery = batteryId;
  modalTitle.textContent = `Battery #${String(batteryId).padStart(2, '0')}`;
  if (window.__lastData) {
    updateModalContent(batteryId, window.__lastData.batteries, window.__lastData.connected);
  }
  modalBackdrop.classList.add('open');
}

function closeBatteryModal() {
  modalBackdrop.classList.remove('open');
  selectedBattery = null;
}

function updateModalContent(batteryId, values, connected) {
  const idx = batteryId - 1;
  const v = values ? values[idx] : undefined;
  const isConnected = connected ? connected[idx] !== false : true;
  modalSoc.textContent = v !== undefined ? `${v.toFixed(1)}%` : '—';
  modalStatus.textContent = isConnected ? 'Connected' : 'Disconnected';
  modalStatus.className = isConnected ? 'ok' : 'bad';
  modalDisconnect.style.display = isConnected ? 'inline-flex' : 'none';
  modalConnect.style.display = isConnected ? 'none' : 'inline-flex';
}

modalClose.addEventListener('click', closeBatteryModal);
modalBackdrop.addEventListener('click', (e) => {
  if (e.target === modalBackdrop) closeBatteryModal();
});

async function setBatteryConnection(batteryId, action) {
  const btn = action === 'disconnect' ? modalDisconnect : modalConnect;
  btn.disabled = true;
  try {
    await fetch(`/api/battery/${batteryId}/${action}`, { method: 'POST' });
  } finally {
    setTimeout(() => (btn.disabled = false), 1000);
  }
}

modalDisconnect.addEventListener('click', () => {
  if (selectedBattery !== null) setBatteryConnection(selectedBattery, 'disconnect');
});
modalConnect.addEventListener('click', () => {
  if (selectedBattery !== null) setBatteryConnection(selectedBattery, 'connect');
});

// ============================================================
// Pulse animation along the pipeline
// Modbus is request/response: a small amber pulse travels from the gateway
// back to the batteries (the read request), then a normal pulse travels the
// other way carrying the register values (the response). MQTT publish is
// one-directional, so the rest of the chain only animates forward.
// ============================================================
function firePulse(pathId, className, duration = 900, reverse = false) {
  const path = document.getElementById(pathId);
  if (!path) return Promise.resolve();
  const len = path.getTotalLength();
  const dot = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
  dot.setAttribute('class', `pulse-dot ${className}`);
  pulseLayer.appendChild(dot);

  return new Promise((resolve) => {
    const start = performance.now();
    function step(now) {
      const t = Math.min(1, (now - start) / duration);
      const dist = reverse ? len * (1 - t) : t * len;
      const point = path.getPointAtLength(dist);
      dot.setAttribute('cx', point.x);
      dot.setAttribute('cy', point.y);
      if (t < 1) {
        requestAnimationFrame(step);
      } else {
        dot.remove();
        resolve();
      }
    }
    requestAnimationFrame(step);
  });
}

async function fireModbusRequestResponse() {
  // Request: gateway -> modbus -> batteries (reverse along line-2 then line-1)
  await firePulse('line-2', 'request', 260, true);
  await firePulse('line-1', 'request', 260, true);
  // Response: batteries -> modbus -> gateway (forward)
  await firePulse('line-1', '', 260, false);
  await firePulse('line-2', '', 260, false);
}

async function fireTelemetryPulseChain() {
  await fireModbusRequestResponse();
  // MQTT publish: gateway -> broker -> server (one-directional, no response pulse)
  await firePulse('line-3', '', 320);
  await firePulse('line-4', '', 320);
}

function fireCandidatePulse(className) {
  firePulse('line-candidate', className, 1300);
}

// ============================================================
// OTA log rendering
// ============================================================
const stageLabels = {
  idle: 'No active update',
  received: 'Deploy command received',
  building: 'Building new Docker image\u2026',
  starting_candidate: 'Starting candidate build for testing\u2026',
  testing: 'Waiting on candidate health check\u2026',
  promoting: 'Build is healthy; replacing previous version\u2026',
  success: 'Update deployed successfully \u2705',
  rollback: 'New build was unhealthy; previous version kept \u21a9\ufe0f',
  error: 'Update pipeline failed',
};

let lastStage = null;
function renderOta(ota) {
  const label = stageLabels[ota.stage] || ota.stage;
  otaLogBody.innerHTML = `<span class="stage-${ota.stage}">${label}</span>` +
    (ota.detail ? `<br><span style="color:var(--text-muted); font-size:12px">${ota.detail}</span>` : '');

  const testingStages = ['starting_candidate', 'testing'];
  candidateNode.style.opacity = testingStages.includes(ota.stage) ? '1' : '0';

  if (ota.stage !== lastStage) {
    if (ota.stage === 'testing') {
      fireCandidatePulse('warn');
    } else if (ota.stage === 'success' || ota.stage === 'promoting') {
      fireCandidatePulse('');
    } else if (ota.stage === 'rollback' || ota.stage === 'error') {
      fireCandidatePulse('danger');
    }
    lastStage = ota.stage;
  }
}

// ============================================================
// connection status + top-level state handling
// ============================================================
function setConnection(connected) {
  connPill.classList.toggle('online', connected);
  connPill.classList.toggle('offline', !connected);
  connLabel.textContent = connected ? 'Online' : 'Disconnected';
}

function timeAgoLabel(ts) {
  if (!ts) return '—';
  const secs = Math.max(0, Math.round(Date.now() / 1000 - ts));
  return secs <= 1 ? 'just now' : `${secs}s ago`;
}

let lastSeenUpdate = null;

function applyState(data) {
  setConnection(!!data.mqtt_connected && !!data.primary_online);
  renderBatteries(data.batteries || [], data.connected || []);
  edgeVersionLabel.textContent = data.edge_version ? `v${data.edge_version}` : 'v—';
  renderOta(data.ota || { stage: 'idle' });

  if (data.last_update && data.last_update !== lastSeenUpdate) {
    lastSeenUpdate = data.last_update;
    fireTelemetryPulseChain();
  }
  lastUpdateEl.textContent = `Last update: ${timeAgoLabel(data.last_update)}`;
}

setInterval(() => {
  const el = document.getElementById('last-update');
  if (window.__lastData) {
    el.textContent = `Last update: ${timeAgoLabel(window.__lastData.last_update)}`;
  }
}, 1000);

// ---- main state websocket ----
function connectWs() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/ws`);

  ws.onopen = () => setConnection(true);
  ws.onclose = () => { setConnection(false); setTimeout(connectWs, 2000); };
  ws.onerror = () => ws.close();

  ws.onmessage = (evt) => {
    const msg = JSON.parse(evt.data);
    if (msg.type === 'state') {
      window.__lastData = msg.data;
      applyState(msg.data);
    }
  };
}
connectWs();

// ---- OTA buttons ----
document.getElementById('btn-deploy').addEventListener('click', async (e) => {
  e.target.disabled = true;
  try {
    await fetch('/api/ota/deploy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ simulate_bug: false }),
    });
  } finally {
    setTimeout(() => (e.target.disabled = false), 3000);
  }
});

document.getElementById('btn-deploy-bug').addEventListener('click', async (e) => {
  e.target.disabled = true;
  try {
    await fetch('/api/ota/deploy', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ simulate_bug: true }),
    });
  } finally {
    setTimeout(() => (e.target.disabled = false), 3000);
  }
});

// ============================================================
// Generic pipeline-node detail modal
// Clicking any box in the diagram opens this, with content specific to
// that node: live server state, live EMQX message stream, or live edge
// container logs (with a second tab for the Docker images that were built
// from that same edge/ source).
// ============================================================
let currentNodeType = null;
let nodeModalCleanup = null; // call to stop any interval/websocket started by the open tab

function closeNodeModal() {
  if (nodeModalCleanup) { nodeModalCleanup(); nodeModalCleanup = null; }
  nodeModalBackdrop.classList.remove('open');
  currentNodeType = null;
}

nodeModalClose.addEventListener('click', closeNodeModal);
nodeModalBackdrop.addEventListener('click', (e) => {
  if (e.target === nodeModalBackdrop) closeNodeModal();
});

document.querySelectorAll('.node-clickable').forEach((node) => {
  node.addEventListener('click', () => openNodeModal(node.dataset.node));
});

function openNodeModal(type) {
  if (nodeModalCleanup) { nodeModalCleanup(); nodeModalCleanup = null; }
  currentNodeType = type;
  nodeModalBackdrop.classList.add('open');
  nodeModalTabs.innerHTML = '';

  if (type === 'server') {
    nodeModalTitle.textContent = 'FastAPI Server — current data';
    renderServerModalBody();
  } else if (type === 'broker') {
    nodeModalTitle.textContent = 'EMQX — live message stream';
    startMqttStream();
  } else if (type === 'edge') {
    nodeModalTitle.textContent = 'Embedded Gateway (batops-edge)';
    setupTabs(['Live logs', 'Docker images'], (i) => (i === 0 ? startLogStream('edge') : renderImagesTab()));
  } else if (type === 'candidate') {
    nodeModalTitle.textContent = 'Candidate build (batops-edge-candidate)';
    startLogStream('edge-candidate');
  } else if (type === 'modbus') {
    nodeModalTitle.textContent = 'Modbus — request/response';
    renderModbusInfo();
  } else if (type === 'batteries') {
    nodeModalTitle.textContent = '20 simulated batteries';
    renderBatteriesInfo();
    closeNodeModal();
    document.querySelector('.batteries-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
    return;
  }
}

function setupTabs(labels, onSelect) {
  labels.forEach((label, i) => {
    const btn = document.createElement('button');
    btn.className = `modal-tab${i === 0 ? ' active' : ''}`;
    btn.textContent = label;
    btn.addEventListener('click', () => {
      nodeModalTabs.querySelectorAll('.modal-tab').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      if (nodeModalCleanup) { nodeModalCleanup(); nodeModalCleanup = null; }
      onSelect(i);
    });
    nodeModalTabs.appendChild(btn);
  });
  onSelect(0);
}

// ---- Server data tab ----
function renderServerModalBody() {
  const d = window.__lastData;
  if (!d) {
    nodeModalBody.innerHTML = '<p class="msg-empty">Waiting for data from the server\u2026</p>';
    return;
  }
  const connectedCount = (d.connected || []).filter((c) => c !== false).length;
  const strip = (d.batteries || []).map((v, i) => {
    const isConnected = d.connected ? d.connected[i] !== false : true;
    const cls = !isConnected ? 'off' : levelClass(v) || '';
    return `<div class="mini-battery ${cls}" title="#${i + 1}: ${v.toFixed(1)}%"><span style="height:${Math.max(4, v)}%"></span></div>`;
  }).join('');

  nodeModalBody.innerHTML = `
    <table class="kv-table">
      <tr><td>MQTT connection</td><td>${d.mqtt_connected ? 'Connected' : 'Disconnected'}</td></tr>
      <tr><td>Primary edge online</td><td>${d.primary_online ? 'Yes' : 'No'}</td></tr>
      <tr><td>Candidate edge online</td><td>${d.candidate_online ? 'Yes' : 'No'}</td></tr>
      <tr><td>Edge version</td><td>${d.edge_version ? escapeHtml(d.edge_version) : '—'}</td></tr>
      <tr><td>Batteries connected</td><td>${connectedCount} / ${NUM_BATTERIES}</td></tr>
      <tr><td>Last telemetry update</td><td>${timeAgoLabel(d.last_update)}</td></tr>
      <tr><td>OTA stage</td><td>${escapeHtml(d.ota ? d.ota.stage : 'idle')}</td></tr>
    </table>
    <p style="color:var(--text-muted); font-size:12px; margin:14px 0 4px;">Live charge levels currently held in server memory:</p>
    <div class="mini-battery-strip">${strip}</div>
  `;
}

// ---- EMQX message stream tab ----
function startMqttStream() {
  nodeModalBody.innerHTML = '<div class="msg-log" id="live-msg-log"><div class="msg-empty">Connecting\u2026</div></div>';
  const logEl = document.getElementById('live-msg-log');
  let count = 0;
  const MAX_ROWS = 200;

  function fmtTime(ts) {
    if (!ts) return '';
    return new Date(ts * 1000).toLocaleTimeString();
  }
  function prettyPayload(raw) {
    try { return JSON.stringify(JSON.parse(raw), null, 2); } catch { return raw; }
  }
  function addEntry(entry) {
    if (logEl.querySelector('.msg-empty')) logEl.innerHTML = '';
    const row = document.createElement('div');
    row.className = 'msg-row';
    row.innerHTML = `
      <span class="msg-topic">${escapeHtml(entry.topic)}</span>
      <span class="msg-ts">${fmtTime(entry.ts)}</span>
      <span class="msg-payload">${escapeHtml(prettyPayload(entry.payload))}</span>
    `;
    logEl.insertBefore(row, logEl.firstChild);
    count += 1;
    while (logEl.children.length > MAX_ROWS) logEl.removeChild(logEl.lastChild);
  }

  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/ws/mqtt`);
  ws.onmessage = (evt) => {
    const msg = JSON.parse(evt.data);
    if (msg.type === 'backlog') {
      logEl.innerHTML = '';
      count = 0;
      [...msg.data].reverse().forEach(addEntry);
      if (msg.data.length === 0) logEl.innerHTML = '<div class="msg-empty">No messages yet\u2026</div>';
    } else if (msg.type === 'message') {
      addEntry(msg.data);
    }
  };

  nodeModalCleanup = () => ws.close();
}

// ---- Edge / candidate log tabs ----
function startLogStream(key) {
  nodeModalBody.innerHTML = '<div class="log-viewer">Loading logs\u2026</div>';
  const viewer = nodeModalBody.querySelector('.log-viewer');

  function colorize(line) {
    const escaped = escapeHtml(line);
    if (/error|exception|traceback/i.test(line)) return `<span class="log-line-error">${escaped}</span>`;
    if (/warn/i.test(line)) return `<span class="log-line-warn">${escaped}</span>`;
    return escaped;
  }

  async function poll() {
    try {
      const res = await fetch(`/api/logs/${key}?tail=250`);
      const data = await res.json();
      if (!data.ok) {
        viewer.innerHTML = `<span class="log-line-warn">${escapeHtml(data.error || 'Container is not available right now.')}</span>`;
        return;
      }
      const wasAtBottom = viewer.scrollTop + viewer.clientHeight >= viewer.scrollHeight - 20;
      viewer.innerHTML = data.logs.split('\n').map(colorize).join('\n');
      if (wasAtBottom) viewer.scrollTop = viewer.scrollHeight;
    } catch (e) {
      viewer.innerHTML = `<span class="log-line-error">Failed to load logs: ${escapeHtml(String(e))}</span>`;
    }
  }

  poll();
  const interval = setInterval(poll, 2500);
  nodeModalCleanup = () => clearInterval(interval);
}

// ---- Docker images tab (inside the Edge node modal) ----
function renderImagesTab() {
  nodeModalBody.innerHTML = '<p class="image-empty">Loading\u2026</p>';

  function fmtDate(iso) {
    if (!iso) return '—';
    return new Date(iso).toLocaleString();
  }

  async function load() {
    try {
      const res = await fetch('/api/images');
      const data = await res.json();
      const images = data.images || [];
      if (images.length === 0) {
        nodeModalBody.innerHTML = '<p class="image-empty">No edge images built yet. Click "Deploy Edge Update" to build the first one.</p>';
        return;
      }
      nodeModalBody.innerHTML = `
        <table class="image-table">
          <thead><tr><th>Tag</th><th>Created</th><th>Size</th></tr></thead>
          <tbody>
            ${images.map((img) => `
              <tr>
                <td>${img.tags.map((t) => `<span class="image-tag">${escapeHtml(t)}</span>`).join('<br>')}</td>
                <td>${fmtDate(img.created)}</td>
                <td>${img.size_mb} MB</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      `;
    } catch (e) {
      nodeModalBody.innerHTML = `<p class="image-empty">Could not load images: ${escapeHtml(String(e))}</p>`;
    }
  }

  load();
  const interval = setInterval(load, 8000);
  nodeModalCleanup = () => clearInterval(interval);
}

// ---- Modbus info tab ----
function renderModbusInfo() {
  nodeModalBody.innerHTML = `
    <p style="margin:0 0 14px; line-height:1.7; font-size:13.5px; color:var(--text);">
      Modbus TCP is a <strong>request/response</strong> protocol, unlike MQTT which is
      publish/subscribe. Every read cycle, the embedded gateway acts as the Modbus
      <em>client</em>: it sends a "read holding registers" request to the battery pack,
      which acts as the Modbus <em>server</em> and replies with the 20 charge values.
    </p>
    <p style="margin:0 0 14px; line-height:1.7; font-size:13.5px; color:var(--text-muted);">
      Watch the diagram: a small amber dot travels from the gateway back toward the
      batteries first (the request), then a brighter dot travels the other way
      carrying the values (the response). Only after that round-trip completes does
      the gateway publish the result forward over MQTT to EMQX and the server.
    </p>
    <table class="kv-table">
      <tr><td>Function used</td><td>Read Holding Registers (FC 03)</td></tr>
      <tr><td>Registers read</td><td>0–19 (one per battery)</td></tr>
      <tr><td>Poll interval</td><td>Every 2 seconds</td></tr>
    </table>
  `;
}

function renderBatteriesInfo() {
  // Reserved for future use; clicking this node currently just scrolls to the grid.
}
