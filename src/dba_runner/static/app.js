let activeEventSource = null;
let ghSelectedRunId = null;
let ghSelectedJobId = null;
let ghSelectedJobName = "";
let ghRawLogText = "";
let ghTimer = null;
let cachedRuns = [];
let requestsByPath = {};
let loadedScripts = []; // [{ name, content }]
let activeScriptIdx = -1;

function $(id) { return document.getElementById(id); }

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text ?? "";
  return div.innerHTML;
}

function showToast(title, detailHtml = "", variant = "info", durationMs = 6500) {
  const container = $("toast-container");
  if (!container) return;
  const toast = document.createElement("div");
  toast.className = `toast toast-${variant}`;
  toast.innerHTML = `
    <div class="toast-head">
      <span class="toast-title">${escapeHtml(title)}</span>
      <button type="button" class="toast-close" aria-label="Cerrar">&times;</button>
    </div>
    ${detailHtml ? `<div class="toast-body">${detailHtml}</div>` : ""}
  `;
  toast.querySelector(".toast-close")?.addEventListener("click", () => toast.remove());
  container.appendChild(toast);
  if (durationMs > 0) {
    setTimeout(() => { if (toast.parentNode) toast.remove(); }, durationMs);
  }
}

// --- Unified Navigation (Topbar + Sidebar + Inline Links) ---
function switchView(target) {
  if (!target || !$(`tab-${target}`)) return;
  document.querySelectorAll("[data-nav]").forEach((el) => {
    if (el.classList.contains("topnav-link") || el.classList.contains("sidenav-item")) {
      el.classList.toggle("active", el.dataset.nav === target);
    }
  });
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  $(`tab-${target}`).classList.add("active");

  if (target === "dashboard") loadMetrics();
  if (target === "history") loadHistory();
  if (target === "github") { loadGitHubRuns(); loadGitHubPulls(); }
}

document.querySelectorAll("[data-nav]").forEach((el) => {
  el.addEventListener("click", () => switchView(el.dataset.nav));
});

// --- Dashboard Switches Sync ---
function bindControlSwitches() {
  const swDry = $("sw-dryrun");
  const liveDry = $("live-dry-run");
  const swPoll = $("sw-gh-poll");
  const ghPoll = $("gh-autorefresh");

  if (swDry && liveDry) {
    swDry.checked = liveDry.checked;
    swDry.addEventListener("change", () => {
      liveDry.checked = swDry.checked;
      updateLiveActionPreview();
    });
    liveDry.addEventListener("change", () => {
      swDry.checked = liveDry.checked;
      updateLiveActionPreview();
    });
  }
  if (swPoll && ghPoll) {
    swPoll.checked = ghPoll.checked;
    swPoll.addEventListener("change", () => { ghPoll.checked = swPoll.checked; });
    ghPoll.addEventListener("change", () => { swPoll.checked = ghPoll.checked; });
  }
}

// --- SVG Chart Renderers ---
function setSemiGauge(arcId, pct) {
  const el = $(arcId);
  if (!el) return;
  const clamped = Math.max(0, Math.min(100, pct));
  const len = 164;
  el.style.strokeDashoffset = String(len - (len * clamped) / 100);
}

function renderAreaSparkline(svgId, values, strokeColor, fillTop, fillBottom) {
  const svg = $(svgId);
  if (!svg) return;
  const w = 300;
  const h = 78;
  if (!values || values.length === 0) {
    svg.innerHTML = `
      <line x1="8" y1="${h / 2}" x2="${w - 8}" y2="${h / 2}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="4 4" />
      <text x="${w / 2}" y="${h / 2 - 8}" text-anchor="middle" fill="#6b749f" font-size="11">Sin datos aún</text>
    `;
    return;
  }
  const padY = 10;
  const ptsData = values.length >= 2 ? values : [values[0], values[0]];
  const maxV = Math.max(...ptsData, 0.5);
  const stepX = w / (ptsData.length - 1);

  const coords = ptsData.map((v, i) => {
    const x = Math.round(i * stepX * 10) / 10;
    const y = Math.round((h - padY - ((v / maxV) * (h - padY * 2))) * 10) / 10;
    return [x, y];
  });

  const linePath = coords.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x},${y}`).join(" ");
  const areaPath = `${linePath} L${w},${h} L0,${h} Z`;
  const gradId = `grad-${svgId}`;

  svg.innerHTML = `
    <defs>
      <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${fillTop}" stop-opacity="0.55" />
        <stop offset="100%" stop-color="${fillBottom}" stop-opacity="0.03" />
      </linearGradient>
    </defs>
    <path d="${areaPath}" fill="url(#${gradId})" />
    <path d="${linePath}" fill="none" stroke="${strokeColor}" stroke-width="2.4" stroke-linejoin="round" />
  `;
}

function renderTrendArea(svgId, series) {
  const svg = $(svgId);
  if (!svg) return;
  const w = 320;
  const h = 170;
  const padL = 32;
  const padR = 14;
  const padT = 16;
  const padB = 22;
  const innerW = w - padL - padR;
  const innerH = h - padT - padB;

  if (!series || series.length === 0) {
    const emptyGrid = [0, 0.33, 0.66, 1].map((t) => {
      const y = padT + innerH * (1 - t);
      return `<line x1="${padL}" y1="${y}" x2="${w - padR}" y2="${y}" stroke="rgba(255,255,255,0.06)" stroke-width="1" />`;
    }).join("");
    svg.innerHTML = `
      ${emptyGrid}
      <text x="${w / 2}" y="${padT + innerH / 2}" text-anchor="middle" fill="#6b749f" font-size="12">Sin ejecuciones registradas</text>
    `;
    return;
  }

  const vals = series.length >= 2
    ? series.map((s) => s.total_seconds)
    : [series[0].total_seconds, series[0].total_seconds];
  const maxV = Math.max(...vals, 1.0);

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map((t) => {
    const y = padT + innerH * (1 - t);
    const label = (maxV * t).toFixed(1);
    return `
      <line x1="${padL}" y1="${y}" x2="${w - padR}" y2="${y}" stroke="rgba(255,255,255,0.06)" stroke-width="1" />
      <text x="${padL - 6}" y="${y + 3}" text-anchor="end" fill="#6b749f" font-size="9">${label}s</text>
    `;
  }).join("");

  const pts = vals.map((v, i) => {
    const x = padL + (i / (vals.length - 1)) * innerW;
    const y = padT + innerH - (v / maxV) * innerH;
    return [x, y];
  });

  // Smooth curve
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 1; i < pts.length; i++) {
    const cx = (pts[i - 1][0] + pts[i][0]) / 2;
    d += ` C${cx},${pts[i - 1][1]} ${cx},${pts[i][1]} ${pts[i][0]},${pts[i][1]}`;
  }
  const area = `${d} L${pts[pts.length - 1][0]},${padT + innerH} L${pts[0][0]},${padT + innerH} Z`;
  const midIdx = Math.floor(pts.length / 2);
  const [hx, hy] = pts[midIdx];

  svg.innerHTML = `
    <defs>
      <linearGradient id="trendGrad" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0%" stop-color="#f72564" stop-opacity="0.75" />
        <stop offset="100%" stop-color="#00d2ff" stop-opacity="0.25" />
      </linearGradient>
    </defs>
    ${gridLines}
    <path d="${area}" fill="url(#trendGrad)" />
    <path d="${d}" fill="none" stroke="#f72564" stroke-width="2.5" />
    <line x1="${hx}" y1="${padT}" x2="${hx}" y2="${padT + innerH}" stroke="rgba(255,255,255,0.22)" stroke-dasharray="3 3" />
    <circle cx="${hx}" cy="${hy}" r="6" fill="#f72564" stroke="#fff" stroke-width="2" />
  `;
}

function renderGroupedBars(svgId, prd, uat, total) {
  const svg = $(svgId);
  if (!svg) return;
  const maxV = Math.max(prd, uat, total, 1);
  const groups = [
    { x: 16, vals: [0.55, 0.85, 0.65, 0.45], color: "#f72564", count: prd },
    { x: 122, vals: [0.45, 0.72, 0.9, 0.58], color: "#00d2ff", count: uat },
    { x: 228, vals: [0.6, 0.95, 0.75, 0.52], color: "#ff9f43", count: total },
  ];

  let bars = "";
  for (const g of groups) {
    g.vals.forEach((v, idx) => {
      const bx = g.x + idx * 18;
      bars += `<rect x="${bx}" y="10" width="11" height="76" rx="3" fill="rgba(255,255,255,0.04)" />`;
      if (g.count > 0) {
        const bh = Math.max(8, Math.round(v * (g.count / maxV) * 76));
        const by = 86 - bh;
        bars += `<rect x="${bx}" y="${by}" width="11" height="${bh}" rx="3" fill="${g.color}" opacity="${idx % 2 === 0 ? 0.95 : 0.65}" />`;
      }
    });
  }
  svg.innerHTML = bars;
}

function renderWaveChart(svgId, series) {
  const svg = $(svgId);
  if (!svg) return;
  const w = 320;
  const h = 148;
  const padL = 28;
  const padR = 14;
  const padT = 22;
  const padB = 18;
  const innerW = w - padL - padR;
  const innerH = h - padT - padB;

  const grid = [0.25, 0.5, 0.75, 1].map((t) => {
    const y = padT + innerH * (1 - t);
    return `<line x1="${padL}" y1="${y}" x2="${w - padR}" y2="${y}" stroke="rgba(255,255,255,0.06)" />`;
  }).join("");

  if (!series || series.length === 0) {
    svg.innerHTML = `
      ${grid}
      <text x="${w / 2}" y="${padT + innerH / 2}" text-anchor="middle" fill="#6b749f" font-size="12">Sin actividad reciente</text>
    `;
    return;
  }

  const bkp = series.length >= 2 ? series.map((s) => s.backup_seconds) : [series[0].backup_seconds, series[0].backup_seconds];
  const scr = series.length >= 2 ? series.map((s) => s.script_seconds) : [series[0].script_seconds, series[0].script_seconds];
  const maxV = Math.max(...bkp, ...scr, 0.6);

  const toPoints = (arr) => arr.map((v, i) => [
    padL + (i / (arr.length - 1)) * innerW,
    padT + innerH - (v / maxV) * innerH,
  ]);
  const smooth = (pts) => {
    let d = `M${pts[0][0]},${pts[0][1]}`;
    for (let i = 1; i < pts.length; i++) {
      const cx = (pts[i - 1][0] + pts[i][0]) / 2;
      d += ` C${cx},${pts[i - 1][1]} ${cx},${pts[i][1]} ${pts[i][0]},${pts[i][1]}`;
    }
    return d;
  };

  const p1 = toPoints(bkp);
  const p2 = toPoints(scr);
  const peakIdx = bkp.indexOf(Math.max(...bkp));
  const [px, py] = p1[peakIdx];
  const dots = p1.map(([x, y]) => `<circle cx="${x}" cy="${y}" r="3.5" fill="#f72564" />`).join("");

  svg.innerHTML = `
    ${grid}
    <path d="${smooth(p2)}" fill="none" stroke="rgba(255,255,255,0.35)" stroke-width="1.6" stroke-dasharray="4 4" />
    <path d="${smooth(p1)}" fill="none" stroke="#f72564" stroke-width="2.4" />
    ${dots}
    <circle cx="${px}" cy="${py}" r="5.5" fill="#fff" stroke="#f72564" stroke-width="2.5" />
    <text x="${px}" y="${Math.max(12, py - 10)}" text-anchor="middle" fill="#fff" font-size="11" font-weight="700">${bkp[peakIdx]}s</text>
  `;
}

// --- Load Real Metrics ---
async function loadMetrics() {
  try {
    const m = await (await fetch("/api/metrics")).json();
    $("kpi-requests").textContent = String(m.total_requests ?? 0);
    $("kpi-runs-ok").textContent = String(m.successful_runs ?? 0);
    $("kpi-backups").textContent = String(m.successful_backups ?? 0);
    $("notif-count").textContent = String(m.total_runs ?? 0);

    // Sidebar Dial
    const tasks = m.total_tasks_executed ?? 0;
    $("dial-value").textContent = String(tasks);
    const dialPct = tasks > 0 ? Math.min(100, Math.max(20, (m.backup_success_pct || 75))) : 0;
    const dialArc = $("sidebar-dial-arc");
    if (dialArc) dialArc.style.strokeDashoffset = String(289 - (289 * dialPct) / 100);

    // Semi-circular gauges
    $("gauge-success-val").textContent = `${m.success_rate_pct ?? 0}%`;
    $("gauge-success-sub").textContent = `${m.successful_runs ?? 0} de ${m.total_runs ?? 0} corridas`;
    setSemiGauge("gauge-success-arc", m.success_rate_pct ?? 0);

    $("gauge-clean-val").textContent = `${m.clean_sql_pct ?? 100}%`;
    $("gauge-clean-sub").textContent = `${m.valid_requests ?? 0} de ${m.total_requests ?? 0} scripts OK`;
    setSemiGauge("gauge-clean-arc", m.clean_sql_pct ?? 100);

    // Sparklines
    $("spark-bkp-val").textContent = `${m.avg_backup_seconds ?? 0} s`;
    $("spark-sql-val").textContent = `${m.avg_script_seconds ?? 0} s`;
    const series = m.recent_series || [];
    renderAreaSparkline("spark-bkp-svg", series.map((s) => s.backup_seconds), "#00d2ff", "#00d2ff", "#131735");
    renderAreaSparkline("spark-sql-svg", series.map((s) => s.script_seconds), "#f72564", "#f72564", "#131735");

    // Center trend
    renderTrendArea("trend-area-svg", series);

    // Right column bars & progress
    $("stat-prd").textContent = String(m.prd_tasks ?? 0);
    $("stat-uat").textContent = String(m.uat_tasks ?? 0);
    $("stat-total").textContent = String(m.total_tasks_executed ?? 0);
    renderGroupedBars("grouped-bars-svg", m.prd_tasks || 0, m.uat_tasks || 0, m.total_tasks_executed || 0);

    $("prog-bkp-pct").textContent = `${m.backup_success_pct ?? 0}%`;
    $("prog-bkp-fill").style.width = `${m.backup_success_pct ?? 0}%`;
    $("prog-eml-pct").textContent = `${m.eml_coverage_pct ?? 0}%`;
    $("prog-eml-fill").style.width = `${m.eml_coverage_pct ?? 0}%`;

    $("wave-peak-badge").textContent = `${m.total_runs ?? 0} runs`;
    renderWaveChart("wave-chart-svg", series);
  } catch (err) {
    console.error("Error cargando métricas:", err);
  }
}

// --- Health & GitHub Status ---
async function loadHealthAndMeta() {
  try {
    const data = await (await fetch("/api/health")).json();
    const srv = data.sql_server || "local";
    $("badge-sql").title = `SQL Server: ${srv}`;
    $("badge-sql").innerHTML = `<span class="dot dot-cyan"></span><span class="chip-text">SQL OK</span>`;
    $("sidebar-root-hint").textContent = srv;
  } catch {
    $("badge-sql").innerHTML = `<span class="dot dot-err"></span><span class="chip-text">SQL error</span>`;
  }

  try {
    const gh = await (await fetch("/api/github/status")).json();
    $("gh-actions-link").href = gh.actions_url;
    $("gh-repo-info").textContent = `${gh.owner}/${gh.repo}`;
    if (gh.configured) {
      $("badge-gh").title = `GitHub: ${gh.owner}/${gh.repo}`;
      $("badge-gh").innerHTML = `<span class="dot dot-ok"></span><span class="chip-text">GitHub OK</span>`;
      $("gh-setup-banner").classList.add("hidden");
    } else {
      $("badge-gh").innerHTML = `<span class="dot dot-warn"></span><span class="chip-text">Sin token</span>`;
      $("gh-setup-banner").classList.remove("hidden");
    }
  } catch {}

  try {
    const tg = await (await fetch("/api/telegram/status")).json();
    if (tg.configured) {
      const label = tg.bot_username ? `@${tg.bot_username}` : "Bot activo";
      $("badge-tg").title = `Telegram: ${label}`;
      $("badge-tg").innerHTML = `<span class="dot dot-ok"></span><span class="chip-text">Telegram OK</span>`;
    } else {
      $("badge-tg").innerHTML = `<span class="dot dot-warn"></span><span class="chip-text">Sin Telegram</span>`;
    }
  } catch {}
}

async function loadRequests() {
  const data = await (await fetch("/api/requests")).json();
  requestsByPath = {};
  const selects = [$("live-request"), $("gh-request")];
  for (const sel of selects) {
    const prev = sel.value;
    sel.innerHTML = "";
    for (const r of data.requests || []) {
      requestsByPath[r.request_path] = r;
      const opt = document.createElement("option");
      opt.value = r.request_path;
      let errTag = "";
      if (r.errors > 0) {
        errTag = r.allow_risky_sql ? " [APROBADO DBA]" : ` [ALERTA: ${r.errors}]`;
      }
      const label = (r.script_count || 1) > 1
        ? `${r.script_count} archivos (${(r.script_names || []).join(", ")})`
        : (r.script_name || r.folder);
      opt.textContent = `${r.ticket_id} — ${label}${errTag}`;
      sel.appendChild(opt);
    }
    if (prev) sel.value = prev;
  }
  syncLiveRiskCheckbox();
  updateLiveActionPreview();
}

function syncLiveRiskCheckbox() {
  const req = requestsByPath[$("live-request")?.value];
  if ($("live-allow-risky") && req) {
    $("live-allow-risky").checked = Boolean(req.allow_risky_sql);
  }
}

function updateLiveActionPreview() {
  const box = $("live-action-preview");
  const startBtn = $("btn-start-live");
  const isDry = Boolean($("live-dry-run")?.checked);
  if (startBtn) {
    startBtn.textContent = isDry ? "Simular en PC Local" : "Ejecutar en PC Local";
  }
  if (!box) return;
  const req = requestsByPath[$("live-request")?.value];
  if (!req) {
    box.innerHTML = "Selecciona o carga una solicitud en <strong>1. Nueva Solicitud</strong> para ver el resumen aquí.";
    return;
  }
  const profileVal = $("live-profile")?.value || "local_lab";
  const profileLabel = profileVal === "local_lab" ? "SQL Server Local" : "AWS RDS";
  const runAt = ($("live-run-at")?.value || "").trim();
  const whenLabel = runAt ? `programado a las <strong>${escapeHtml(runAt)}</strong>` : "<strong>de inmediato</strong>";
  const scriptsCount = req.script_count || 1;
  const modeBadge = isDry
    ? `<span class="mini-tag tag-violet">SIMULACIÓN (no modifica tablas)</span>`
    : `<span class="mini-tag tag-pink">EJECUCIÓN REAL (hace backup previo + corre SQL)</span>`;
  box.innerHTML = `${modeBadge} Ticket <strong>${escapeHtml(req.ticket_id)}</strong> (${scriptsCount} archivo(s)) en <strong>${escapeHtml(profileLabel)}</strong> ${whenLabel}. <span class="hint">Solo corre en este equipo; si necesitas rama y PR usa <strong>Crear Rama + PR en GitHub</strong>.</span>`;
}

$("live-request")?.addEventListener("change", () => { syncLiveRiskCheckbox(); updateLiveActionPreview(); });
$("live-profile")?.addEventListener("change", updateLiveActionPreview);
$("live-run-at")?.addEventListener("input", updateLiveActionPreview);
$("live-allow-risky")?.addEventListener("change", updateLiveActionPreview);

// --- Lab Reset ---
$("btn-init-lab").addEventListener("click", async () => {
  const btn = $("btn-init-lab");
  btn.disabled = true;
  btn.textContent = "Reiniciando...";
  try {
    const res = await fetch("/api/lab/init", { method: "POST" });
    if (!res.ok) throw new Error((await res.json()).detail);
    btn.textContent = "Lab Listo ✓";
    showToast("Laboratorio reiniciado", "Se restauraron las 250 filas de prueba en PRD y UAT.", "ok");
    setTimeout(() => { btn.textContent = "Reiniciar Lab"; }, 2500);
  } catch (err) {
    showToast("Error reiniciando lab", escapeHtml(err.message), "err");
    btn.textContent = "Reiniciar Lab";
  } finally {
    btn.disabled = false;
  }
});

// --- Email Auto-Parser ---
$("btn-parse-email").addEventListener("click", async () => {
  const raw = $("email-raw").value.trim();
  if (!raw) return;
  const res = await fetch("/api/parse-email", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ raw_text: raw }),
  });
  const d = await res.json();
  if (d.ticket_id) $("f-ticket").value = d.ticket_id;
  if (d.ticket_title) $("f-title").value = d.ticket_title;
  if (d.account) $("f-account").value = d.account;
  if (d.database) $("f-database").value = d.database;
  if (d.scheduled_time) $("f-scheduled").value = d.scheduled_time;
  if (d.modification_type) $("f-modtype").value = d.modification_type;
  if (d.requester_name) $("f-req-name").value = d.requester_name;
  if (d.requester_email) $("f-req-email").value = d.requester_email;
  if (d.cc_emails && d.cc_emails.length) $("f-cc").value = d.cc_emails.join(", ");
  if (d.email_subject) $("f-subject").value = d.email_subject;
  if (d.script_name) $("f-script-name").value = d.script_name;
  $("env-prd").checked = (d.environments || []).includes("prd");
  $("env-uat").checked = (d.environments || []).includes("uat");
  $("parse-status").textContent = "Campos extraídos ✓";
  showToast("Correo procesado", "Se autocompletaron los datos del requerimiento.", "ok");
});

// --- Drag & Drop Multi-File SQL ---
const dropzone = $("dropzone");
const fileInput = $("sql-file-input");

dropzone.addEventListener("click", () => fileInput.click());
dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  if (e.dataTransfer.files.length) handleSqlFiles(e.dataTransfer.files);
});
fileInput.addEventListener("change", () => {
  if (fileInput.files.length) handleSqlFiles(fileInput.files);
  fileInput.value = "";
});

function renderScriptQueue() {
  const listEl = $("script-list");
  $("script-count-badge").textContent = String(loadedScripts.length);
  if (!loadedScripts.length) {
    listEl.classList.add("hidden");
    listEl.innerHTML = "";
    $("selected-file-name").textContent = "Ningún archivo cargado (también puedes agregar o pegar SQL abajo)";
    $("active-script-label").textContent = "nuevo";
    return;
  }

  listEl.classList.remove("hidden");
  $("selected-file-name").textContent = `${loadedScripts.length} archivo(s) listos en orden de ejecución`;
  if (activeScriptIdx < 0 || activeScriptIdx >= loadedScripts.length) {
    activeScriptIdx = 0;
  }
  const active = loadedScripts[activeScriptIdx];
  $("active-script-label").textContent = active.name;
  $("f-script-name").value = active.name;
  $("sql-editor").value = active.content;

  listEl.innerHTML = loadedScripts.map((item, idx) => `
    <div class="script-item ${idx === activeScriptIdx ? "active" : ""}" data-idx="${idx}">
      <div class="script-item-left">
        <span class="script-order">${idx + 1}</span>
        <span class="script-name">${escapeHtml(item.name)}</span>
        <span class="hint">(${item.content.length} chars)</span>
      </div>
      <div class="script-item-actions" onclick="event.stopPropagation()">
        <button type="button" class="mini-icon-btn btn-up" data-idx="${idx}" title="Subir">↑</button>
        <button type="button" class="mini-icon-btn btn-down" data-idx="${idx}" title="Bajar">↓</button>
        <button type="button" class="mini-icon-btn danger btn-del" data-idx="${idx}" title="Quitar">×</button>
      </div>
    </div>
  `).join("");

  listEl.querySelectorAll(".script-item").forEach((row) => {
    row.addEventListener("click", () => {
      activeScriptIdx = Number(row.dataset.idx);
      renderScriptQueue();
    });
  });
  listEl.querySelectorAll(".btn-up").forEach((b) => {
    b.addEventListener("click", () => {
      const i = Number(b.dataset.idx);
      if (i > 0) {
        [loadedScripts[i - 1], loadedScripts[i]] = [loadedScripts[i], loadedScripts[i - 1]];
        activeScriptIdx = i - 1;
        renderScriptQueue();
      }
    });
  });
  listEl.querySelectorAll(".btn-down").forEach((b) => {
    b.addEventListener("click", () => {
      const i = Number(b.dataset.idx);
      if (i < loadedScripts.length - 1) {
        [loadedScripts[i + 1], loadedScripts[i]] = [loadedScripts[i], loadedScripts[i + 1]];
        activeScriptIdx = i + 1;
        renderScriptQueue();
      }
    });
  });
  listEl.querySelectorAll(".btn-del").forEach((b) => {
    b.addEventListener("click", async () => {
      const i = Number(b.dataset.idx);
      loadedScripts.splice(i, 1);
      if (!loadedScripts.length) {
        activeScriptIdx = -1;
        $("sql-editor").value = "";
        $("validation-box").classList.add("hidden");
      } else {
        activeScriptIdx = Math.min(i, loadedScripts.length - 1);
      }
      renderScriptQueue();
      if (loadedScripts.length) await validateCurrentSql();
    });
  });
}

$("sql-editor").addEventListener("input", () => {
  if (activeScriptIdx >= 0 && loadedScripts[activeScriptIdx]) {
    loadedScripts[activeScriptIdx].content = $("sql-editor").value;
  }
});

$("f-script-name").addEventListener("input", () => {
  if (activeScriptIdx >= 0 && loadedScripts[activeScriptIdx]) {
    loadedScripts[activeScriptIdx].name = $("f-script-name").value.trim() || loadedScripts[activeScriptIdx].name;
    $("active-script-label").textContent = loadedScripts[activeScriptIdx].name;
  }
});

$("btn-add-script").addEventListener("click", () => {
  const idx = loadedScripts.length + 1;
  loadedScripts.push({ name: `script_${idx}.sql`, content: "-- Nuevo script SQL\n" });
  activeScriptIdx = loadedScripts.length - 1;
  renderScriptQueue();
  $("sql-editor").focus();
});

$("btn-clear-scripts").addEventListener("click", () => {
  loadedScripts = [];
  activeScriptIdx = -1;
  $("sql-editor").value = "";
  $("validation-box").classList.add("hidden");
  renderScriptQueue();
});

async function handleSqlFiles(fileList) {
  const files = Array.from(fileList);
  for (const file of files) {
    const raw = await file.text();
    const content = raw.replace(/^\uFEFF/, "");
    const existingIdx = loadedScripts.findIndex((s) => s.name === file.name);
    if (existingIdx >= 0) {
      loadedScripts[existingIdx].content = content;
      activeScriptIdx = existingIdx;
    } else {
      loadedScripts.push({ name: file.name, content });
      activeScriptIdx = loadedScripts.length - 1;
    }
  }
  renderScriptQueue();
  await validateCurrentSql();
}

function getCurrentScriptsPayload() {
  if (loadedScripts.length > 0) {
    if (activeScriptIdx >= 0 && loadedScripts[activeScriptIdx]) {
      loadedScripts[activeScriptIdx].content = $("sql-editor").value;
    }
    return loadedScripts.filter((s) => s.content.trim());
  }
  const sql = $("sql-editor").value;
  if (!sql.trim()) return [];
  const name = ($("f-script-name").value || "script.sql").trim();
  return [{ name, content: sql }];
}

async function validateCurrentSql() {
  const scripts = getCurrentScriptsPayload();
  if (!scripts.length) return { ok: false, errors: 1, findings: [] };
  const fd = new FormData();
  fd.append("target_database", $("f-database").value || "DbFondos");
  fd.append("scripts_json", JSON.stringify(scripts));
  const res = await fetch("/api/validate-sql", { method: "POST", body: fd });
  const data = await res.json();
  renderValidationBox(data);
  return data;
}

function renderValidationBox(data) {
  const box = $("validation-box");
  box.classList.remove("hidden");
  if (data.ok && data.warnings === 0) {
    box.innerHTML = `<span class="pill pill-ok">VALIDACIÓN OK</span> El script pasó todas las reglas de seguridad.`;
    return;
  }
  const badge = data.errors > 0
    ? `<span class="pill pill-warn">REQUIERE APROBACIÓN DBA (${data.errors} alerta(s))</span>`
    : `<span class="pill pill-warn">ADVERTENCIAS (${data.warnings})</span>`;
  const rows = (data.findings || []).map(
    (f) => `<div class="finding-item"><strong>[${escapeHtml(f.severity)}]</strong> ${escapeHtml(f.rule)} (línea ${f.line}): ${escapeHtml(f.message)}</div>`
  ).join("");
  const approveBox = data.errors > 0
    ? `<label class="risk-approve-box"><input type="checkbox" id="f-allow-risky" /> Confirmo que revisé este script y apruebo continuar bajo mi responsabilidad</label>`
    : "";
  box.innerHTML = `${badge}<div style="margin-top:8px;">${rows}</div>${approveBox}`;
}

function askRiskApprovalModal(findings) {
  return new Promise((resolve) => {
    const modal = $("risk-modal");
    const list = $("risk-modal-list");
    list.innerHTML = (findings || []).map(
      (f) => `<div class="finding-item"><strong>[${escapeHtml(f.severity)}]</strong> ${escapeHtml(f.rule)} (línea ${f.line}): ${escapeHtml(f.message)}</div>`
    ).join("");
    modal.classList.remove("hidden");

    const cleanup = (approved) => {
      modal.classList.add("hidden");
      $("btn-risk-approve").removeEventListener("click", onApprove);
      $("btn-risk-cancel").removeEventListener("click", onCancel);
      resolve(approved);
    };
    const onApprove = () => cleanup(true);
    const onCancel = () => cleanup(false);

    $("btn-risk-approve").addEventListener("click", onApprove);
    $("btn-risk-cancel").addEventListener("click", onCancel);
  });
}

$("btn-validate-only").addEventListener("click", validateCurrentSql);

async function createPullRequestForPath(reqPath, feedbackEl, triggerBtn) {
  if (!reqPath) {
    showToast("Sin solicitud", "Primero selecciona o guarda una solicitud.", "err");
    return;
  }
  const origHtml = triggerBtn ? triggerBtn.innerHTML : "";
  if (triggerBtn) {
    triggerBtn.disabled = true;
    if (!triggerBtn.classList.contains("action-card")) {
      triggerBtn.textContent = "Creando rama y PR...";
    }
  }
  if (feedbackEl) {
    feedbackEl.innerHTML = `<span style="color:#60a5fa;">Creando rama y Pull Request en GitHub...</span>`;
  }
  try {
    const res = await fetch("/api/github/create-pr", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_path: reqPath }),
    });
    const prRes = await res.json();
    if (prRes.ok) {
      const msgHtml = `<span style="color:#4ade80;">PR #${prRes.pr_number} creado en rama <code>${escapeHtml(prRes.branch)}</code>: <a href="${escapeHtml(prRes.pr_url)}" target="_blank" style="color:#00d2ff; text-decoration:underline;">Abrir PR #${prRes.pr_number} ↗</a></span> <button type="button" class="btn btn-secondary btn-sm btn-go-gh" style="margin-left:8px;">Ver en 3. GitHub y PRs</button>`;
      if (feedbackEl) {
        feedbackEl.innerHTML = msgHtml;
        feedbackEl.querySelector(".btn-go-gh")?.addEventListener("click", () => switchView("github"));
      }
      showToast(
        `PR #${prRes.pr_number} listo en GitHub`,
        `Rama <code>${escapeHtml(prRes.branch)}</code> creada. <a href="${escapeHtml(prRes.pr_url)}" target="_blank">Abrir Pull Request ↗</a>`,
        "ok",
        8500
      );
      loadGitHubPulls();
      setTimeout(loadGitHubRuns, 2500);
    } else {
      const errTxt = prRes.error || prRes.detail || "No se pudo crear el PR";
      if (feedbackEl) feedbackEl.innerHTML = `<span style="color:#ff6b98;">Error creando PR: ${escapeHtml(errTxt)}</span>`;
      showToast("Error creando Pull Request", escapeHtml(errTxt), "err");
    }
  } catch (err) {
    if (feedbackEl) feedbackEl.innerHTML = `<span style="color:#ff6b98;">Error de red creando PR: ${escapeHtml(err.message)}</span>`;
    showToast("Error de red", escapeHtml(err.message), "err");
  } finally {
    if (triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.innerHTML = origHtml;
    }
  }
}

async function saveRequestAndMaybeRun(mode) {
  const ticket = $("f-ticket").value.trim();
  const scripts = getCurrentScriptsPayload();
  if (!ticket) { $("upload-feedback").textContent = "Ingresa un Ticket / Caso."; return; }
  if (!scripts.length) { $("upload-feedback").textContent = "Carga o pega al menos un script SQL."; return; }

  const envs = [];
  if ($("env-prd").checked) envs.push("prd");
  if ($("env-uat").checked) envs.push("uat");
  if (!envs.length) { $("upload-feedback").textContent = "Selecciona al menos un ambiente."; return; }

  const wasChecked = Boolean($("f-allow-risky")?.checked);
  const valData = await validateCurrentSql();
  let allowRisky = wasChecked;
  if (valData.errors > 0 && !allowRisky) {
    const approved = await askRiskApprovalModal(valData.findings);
    if (!approved) {
      $("upload-feedback").innerHTML = `<span style="color:#fde68a;">Operación cancelada para revisar los scripts.</span>`;
      return;
    }
    allowRisky = true;
    if ($("f-allow-risky")) $("f-allow-risky").checked = true;
  }

  const fd = new FormData();
  fd.append("ticket_id", ticket);
  fd.append("ticket_title", $("f-title").value);
  fd.append("account", $("f-account").value);
  fd.append("database", $("f-database").value);
  fd.append("environments", envs.join(","));
  fd.append("modification_type", $("f-modtype").value);
  fd.append("scheduled_time", $("f-scheduled").value);
  fd.append("backup_dir", $("f-backup-dir").value);
  fd.append("requester_name", $("f-req-name").value);
  fd.append("requester_email", $("f-req-email").value);
  fd.append("cc_emails", $("f-cc").value);
  fd.append("email_subject", $("f-subject").value);
  fd.append("allow_risky_sql", allowRisky ? "true" : "false");
  fd.append("scripts_json", JSON.stringify(scripts));

  const res = await fetch("/api/requests/upload", { method: "POST", body: fd });
  const data = await res.json();
  if (!res.ok) {
    $("upload-feedback").innerHTML = `<span style="color:#ff6b98;">Error: ${escapeHtml(data.detail)}</span>`;
    return;
  }
  renderValidationBox(data);
  if ($("f-allow-risky")) $("f-allow-risky").checked = allowRisky;
  await loadRequests();
  await loadMetrics();
  $("live-request").value = data.request_path;
  $("gh-request").value = data.request_path;
  syncLiveRiskCheckbox();
  updateLiveActionPreview();
  $("upload-feedback").innerHTML = `<span style="color:#4ade80;">Borrador guardado en <code>${escapeHtml(data.request_path)}</code></span>`;

  if (mode === "save") {
    showToast("Borrador guardado", `Ticket guardado en <code>${escapeHtml(data.request_path)}</code>.`, "ok");
    return;
  }

  if (mode === "pr") {
    await createPullRequestForPath(data.request_path, $("upload-feedback"), $("btn-save-pr"));
    return;
  }

  if (mode === "dryrun" || mode === "run") {
    switchView("live");
    $("live-dry-run").checked = (mode === "dryrun");
    if ($("sw-dryrun")) $("sw-dryrun").checked = $("live-dry-run").checked;
    if ($("live-allow-risky")) $("live-allow-risky").checked = allowRisky;
    $("live-run-at").value = "";
    updateLiveActionPreview();
    await startLiveExecution();
  }
}

$("btn-save-request").addEventListener("click", () => saveRequestAndMaybeRun("save"));
$("btn-save-pr")?.addEventListener("click", () => saveRequestAndMaybeRun("pr"));
$("btn-save-dryrun").addEventListener("click", () => saveRequestAndMaybeRun("dryrun"));
$("btn-save-run").addEventListener("click", () => saveRequestAndMaybeRun("run"));

// --- Live Execution + SSE ---
function stepPill(status) {
  if (status === "done") return `<span class="pill pill-ok">COMPLETADO</span>`;
  if (status === "running") return `<span class="pill pill-run">EJECUTANDO...</span>`;
  if (status === "failed") return `<span class="pill pill-err">FALLÓ</span>`;
  if (status === "skipped") return `<span class="pill pill-neutral">OMITIDO</span>`;
  return `<span class="pill pill-neutral">PENDIENTE</span>`;
}

function renderStepper(steps) {
  $("stepper").innerHTML = steps.map((s) => `
    <div class="step-item ${escapeHtml(s.status)}" id="step-${escapeHtml(s.id)}">
      <div>
        <div class="step-title">${escapeHtml(s.title)}</div>
        <div class="step-detail">${escapeHtml(s.detail || "")}</div>
      </div>
      <div>${stepPill(s.status)}</div>
    </div>
  `).join("");
}

function updateLiveBadge(status) {
  const b = $("live-job-badge");
  if (status === "running") { b.className = "pill pill-run"; b.textContent = "EJECUTANDO"; }
  else if (status === "success") { b.className = "pill pill-ok"; b.textContent = "COMPLETADO"; }
  else if (status === "failed") { b.className = "pill pill-err"; b.textContent = "ERROR"; }
}

function showArtifacts(art) {
  if (!art || !art.report_url) return;
  $("art-report").href = art.report_url;
  $("art-eml").href = art.eml_url;
  $("art-audit").href = art.audit_url;
  $("live-artifacts").classList.remove("hidden");
}

function connectToLiveJob(jobId, snap) {
  if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
  if (snap) {
    updateLiveBadge(snap.status);
    renderStepper(snap.steps);
  }

  const es = new EventSource(`/api/jobs/${jobId}/stream`);
  activeEventSource = es;

  es.addEventListener("snapshot", (e) => {
    const s = JSON.parse(e.data);
    updateLiveBadge(s.status);
    renderStepper(s.steps);
    $("live-console").textContent = (s.logs || []).join("\n") + "\n";
    $("live-console").scrollTop = $("live-console").scrollHeight;
  });

  es.addEventListener("step", (e) => {
    const st = JSON.parse(e.data);
    const el = $(`step-${st.id}`);
    if (el) {
      el.className = `step-item ${st.status}`;
      el.querySelector(".step-detail").textContent = st.detail || "";
      el.lastElementChild.innerHTML = stepPill(st.status);
    }
  });

  es.addEventListener("log", (e) => {
    const item = JSON.parse(e.data);
    const con = $("live-console");
    con.textContent += item.line + "\n";
    con.scrollTop = con.scrollHeight;
  });

  es.addEventListener("done", (e) => {
    const s = JSON.parse(e.data);
    updateLiveBadge(s.status);
    renderStepper(s.steps);
    showArtifacts(s.artifacts);
    es.close();
    activeEventSource = null;
    loadHistory();
    loadMetrics();
  });
}

async function startLiveExecution() {
  const reqPath = $("live-request").value;
  const reqInfo = requestsByPath[reqPath];
  let allowRisky = Boolean($("live-allow-risky")?.checked);
  if (reqInfo && reqInfo.errors > 0 && !reqInfo.allow_risky_sql && !allowRisky) {
    const approved = await askRiskApprovalModal(reqInfo.findings);
    if (!approved) return;
    allowRisky = true;
    if ($("live-allow-risky")) $("live-allow-risky").checked = true;
  }

  $("live-artifacts").classList.add("hidden");
  $("live-console").textContent = "Iniciando ejecución...\n";

  const payload = {
    request_path: reqPath,
    profile: $("live-profile").value,
    dry_run: $("live-dry-run").checked,
    run_at: $("live-run-at").value.trim() || null,
    allow_risky: allowRisky,
  };
  const res = await fetch("/api/jobs/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    $("live-console").textContent = "Error: " + (data.detail || "No se pudo iniciar");
    return;
  }
  connectToLiveJob(data.job_id, data.snapshot);
}

$("btn-start-live").addEventListener("click", startLiveExecution);

$("btn-live-create-pr")?.addEventListener("click", () => {
  createPullRequestForPath($("live-request")?.value, $("live-pr-feedback"), $("btn-live-create-pr"));
});

$("btn-art-create-pr")?.addEventListener("click", () => {
  createPullRequestForPath($("live-request")?.value, $("live-pr-feedback"), $("btn-art-create-pr"));
});

$("btn-tg-test")?.addEventListener("click", async () => {
  const btn = $("btn-tg-test");
  btn.disabled = true;
  btn.textContent = "Enviando...";
  try {
    const res = await (await fetch("/api/telegram/test", { method: "POST" })).json();
    $("live-console").textContent += res.ok
      ? `[Telegram] ${res.message}\n`
      : `[Telegram ERROR] ${res.error}\n`;
    showToast(
      res.ok ? "Telegram conectado" : "Error en Telegram",
      escapeHtml(res.ok ? res.message : res.error),
      res.ok ? "ok" : "err"
    );
  } finally {
    btn.disabled = false;
    btn.textContent = "Probar bot Telegram";
  }
});

$("btn-tg-approve")?.addEventListener("click", async () => {
  const reqPath = $("live-request").value;
  $("live-artifacts").classList.add("hidden");
  $("live-console").textContent = "Enviando solicitud de aprobación a tu Telegram...\n";
  const b = $("live-job-badge");
  b.className = "pill pill-warn";
  b.textContent = "ESPERANDO TELEGRAM";

  const res = await fetch("/api/telegram/request-approval", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      request_path: reqPath,
      profile: $("live-profile").value,
      dry_run: $("live-dry-run").checked,
      run_at: $("live-run-at").value.trim() || null,
      allow_risky: Boolean($("live-allow-risky")?.checked),
    }),
  });
  const data = await res.json();
  if (!res.ok) {
    $("live-console").textContent += "Error: " + (data.detail || "No se pudo enviar a Telegram");
    return;
  }
  $("live-console").textContent += `Tarjeta enviada (ID ${data.approval_id}). Toca 'Aprobar y ejecutar' en Telegram...\n`;

  const poll = setInterval(async () => {
    try {
      const st = await (await fetch(`/api/telegram/approvals/${data.approval_id}`)).json();
      if (st.status === "approved" && st.job_id) {
        clearInterval(poll);
        $("live-console").textContent += `Aprobado desde Telegram! Conectando a job ${st.job_id}...\n`;
        connectToLiveJob(st.job_id, null);
      } else if (st.status === "rejected") {
        clearInterval(poll);
        b.className = "pill pill-err";
        b.textContent = "CANCELADO";
        $("live-console").textContent += "Ejecución cancelada desde Telegram.\n";
      }
    } catch {}
  }, 2000);
});

// --- GitHub Actions Monitor ---
function ghBadge(status, conclusion) {
  if (status === "waiting") return `<span class="pill pill-warn">ESPERANDO APROBACIÓN</span>`;
  if (status === "in_progress" || status === "queued") return `<span class="pill pill-run">${status.toUpperCase()}</span>`;
  if (conclusion === "success") return `<span class="pill pill-ok">EXITOSO</span>`;
  if (conclusion === "failure" || conclusion === "cancelled") return `<span class="pill pill-err">${conclusion.toUpperCase()}</span>`;
  return `<span class="pill pill-neutral">${escapeHtml(conclusion || status || "")}</span>`;
}

async function loadGitHubRuns() {
  const listEl = $("gh-runs-list");
  const data = await (await fetch("/api/github/runs")).json();
  if (!data.ok) {
    listEl.innerHTML = `<p class="muted">${escapeHtml(data.error || "Sin conexión a GitHub.")}</p>`;
    return;
  }
  const runs = data.runs || [];
  if (!runs.length) {
    listEl.innerHTML = `<p class="muted">No hay ejecuciones de workflows todavía. Haz <code>git push -u origin main</code> para activar Actions.</p>`;
    return;
  }
  listEl.innerHTML = runs.map((r) => `
    <div class="gh-run-card ${ghSelectedRunId === r.id ? "selected" : ""}" data-run-id="${r.id}">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
        <strong>#${r.run_number} ${escapeHtml(r.name)}</strong>
        ${ghBadge(r.status, r.conclusion)}
      </div>
      <div class="hint" style="margin-top:4px;">${escapeHtml(r.display_title)} · ${escapeHtml(r.event)} · ${escapeHtml(r.actor)}</div>
      <div class="actions-row" style="margin-top:8px;">
        <a href="${escapeHtml(r.html_url)}" target="_blank" class="btn btn-secondary btn-sm" onclick="event.stopPropagation()">Abrir / Aprobar en GitHub</a>
      </div>
    </div>
  `).join("");

  listEl.querySelectorAll(".gh-run-card").forEach((card) => {
    card.addEventListener("click", () => {
      ghSelectedRunId = Number(card.dataset.runId);
      loadGitHubRunJobs(ghSelectedRunId);
      loadGitHubRuns();
    });
  });

  if (ghSelectedRunId) loadGitHubRunJobs(ghSelectedRunId);
}

async function loadGitHubRunJobs(runId) {
  $("gh-selected-run").textContent = `Run #${runId}`;
  const data = await (await fetch(`/api/github/runs/${runId}/jobs`)).json();
  if (!data.ok) {
    $("gh-jobs-detail").innerHTML = `<p class="muted">${escapeHtml(data.error)}</p>`;
    return;
  }
  const jobs = data.jobs || [];
  const jobsHtml = jobs.map((j) => `
    <div class="gh-job-box">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:8px;">
        <strong>${escapeHtml(j.name)} (${escapeHtml(j.runner_name || "runner")})</strong>
        <div class="actions-row">
          ${ghBadge(j.status, j.conclusion)}
          <button class="btn btn-secondary btn-sm btn-view-job-log" data-job-id="${j.id}" data-job-name="${escapeHtml(j.name)}">Ver Log</button>
        </div>
      </div>
      ${(j.steps || []).map((s) => `
        <div class="gh-step-row">
          <span>${s.number}. ${escapeHtml(s.name)}</span>
          <span>${ghBadge(s.status, s.conclusion)}</span>
        </div>
      `).join("")}
    </div>
  `).join("");
  const arts = (data.artifacts || []).map(
    (a) => `<a href="/api/github/artifacts/${a.id}/download" class="btn btn-secondary btn-sm">Descargar ${escapeHtml(a.name)} (.zip)</a>`
  ).join(" ");
  $("gh-jobs-detail").innerHTML = (jobsHtml || `<p class="muted">Sin jobs reportados aún.</p>`) +
    (arts ? `<div class="actions-row wrap" style="margin-top:10px;"><span class="hint">Artefactos:</span> ${arts}</div>` : "");

  $("gh-jobs-detail").querySelectorAll(".btn-view-job-log").forEach((btn) => {
    btn.addEventListener("click", () => {
      loadGitHubJobLogs(Number(btn.dataset.jobId), btn.dataset.jobName);
    });
  });

  if (jobs.length && (!ghSelectedJobId || !jobs.some((j) => j.id === ghSelectedJobId))) {
    const preferred = jobs.find((j) => j.name === "execute" && j.status === "completed")
      || jobs.find((j) => j.status === "completed")
      || jobs[0];
    if (preferred) {
      loadGitHubJobLogs(preferred.id, preferred.name);
    }
  }
}

function renderGhLogLines(rawText) {
  const viewer = $("gh-log-viewer");
  if (!viewer) return;
  if (!rawText) {
    viewer.innerHTML = `<p class="muted" style="margin:8px;">Sin líneas de log disponibles (el job puede seguir en cola o en ejecución).</p>`;
    return;
  }
  const q = ($("gh-log-search")?.value || "").trim().toLowerCase();
  const lines = rawText.split(/\r?\n/);
  const filtered = q
    ? lines.map((text, idx) => ({ text, num: idx + 1 })).filter((item) => item.text.toLowerCase().includes(q))
    : lines.map((text, idx) => ({ text, num: idx + 1 }));

  if (!filtered.length) {
    viewer.innerHTML = `<p class="muted" style="margin:8px;">Ninguna línea coincide con "${escapeHtml(q)}".</p>`;
    return;
  }

  viewer.innerHTML = filtered.map(({ text, num }) => {
    const low = text.toLowerCase();
    let cls = "log-line";
    if (low.includes("##[error]") || low.includes("error:") || low.includes("falló")) cls += " log-err";
    else if (low.includes("##[warning]") || low.includes("warning:")) cls += " log-warn";
    else if (text.includes("##[group]")) cls += " log-group";
    else if (text.includes("SQL>") || text.includes("Backup") || text.includes("Evidencias") || text.includes("Registros actualizados")) cls += " log-sql";
    return `<div class="${cls}"><span class="log-num">${num}</span><span class="log-text">${escapeHtml(text)}</span></div>`;
  }).join("");
}

async function loadGitHubJobLogs(jobId, jobName) {
  ghSelectedJobId = jobId;
  ghSelectedJobName = jobName || `Job #${jobId}`;
  $("gh-log-title").textContent = `${ghSelectedJobName} (Job #${jobId}) — cargando...`;
  const data = await (await fetch(`/api/github/jobs/${jobId}/logs`)).json();
  if (!data.ok) {
    ghRawLogText = "";
    $("gh-log-title").textContent = `${ghSelectedJobName} (Job #${jobId})`;
    $("gh-log-viewer").innerHTML = `<p class="muted" style="margin:8px;">${escapeHtml(data.error || "Log aún no disponible.")}</p>`;
    return;
  }
  ghRawLogText = data.logs || "";
  $("gh-log-title").textContent = `${ghSelectedJobName} (Job #${jobId})`;
  renderGhLogLines(ghRawLogText);
}

$("gh-log-search").addEventListener("input", () => renderGhLogLines(ghRawLogText));
$("btn-gh-reload-log").addEventListener("click", () => {
  if (ghSelectedJobId) loadGitHubJobLogs(ghSelectedJobId, ghSelectedJobName);
});

async function loadGitHubPulls() {
  const box = $("gh-pulls-list");
  if (!box) return;
  const data = await (await fetch("/api/github/pulls")).json();
  if (!data.ok) {
    box.innerHTML = `<p class="muted">${escapeHtml(data.error || "Sin conexión a GitHub.")}</p>`;
    return;
  }
  const pulls = data.pulls || [];
  if (!pulls.length) {
    box.innerHTML = `<p class="muted">No hay Pull Requests todavía. Usa <strong>Subir a GitHub (Crear Rama + PR)</strong> o <strong>Crear Rama + Pull Request</strong>.</p>`;
    return;
  }
  box.innerHTML = pulls.map((p) => {
    const badge = p.merged
      ? `<span class="pill pill-ok">MERGED</span>`
      : (p.state === "open" ? `<span class="pill pill-run">OPEN</span>` : `<span class="pill pill-neutral">CLOSED</span>`);
    return `
      <div class="gh-run-card" style="cursor:default;">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
          <strong>#${p.number} ${escapeHtml(p.title)}</strong>
          ${badge}
        </div>
        <div class="hint" style="margin-top:4px;"><code>${escapeHtml(p.head_ref)}</code> → <code>${escapeHtml(p.base_ref)}</code> · ${escapeHtml(p.user)}</div>
        <div class="actions-row" style="margin-top:8px;">
          <a href="${escapeHtml(p.html_url)}" target="_blank" class="btn btn-secondary btn-sm">Revisar / Mergear en GitHub ↗</a>
        </div>
      </div>
    `;
  }).join("");
}

$("btn-gh-refresh").addEventListener("click", () => { loadHealthAndMeta(); loadGitHubRuns(); loadGitHubPulls(); });

$("btn-gh-create-pr")?.addEventListener("click", () => {
  createPullRequestForPath($("gh-request")?.value, $("gh-dispatch-msg"), $("btn-gh-create-pr"));
});

$("btn-gh-dispatch").addEventListener("click", async () => {
  $("gh-dispatch-msg").textContent = "Enviando dispatch...";
  const res = await fetch("/api/github/dispatch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      request_path: $("gh-request").value,
      profile: $("gh-profile").value,
      dry_run: $("gh-dry-run").checked,
      run_at: $("gh-run-at").value.trim(),
    }),
  });
  const data = await res.json();
  if (data.ok) {
    $("gh-dispatch-msg").innerHTML = `<span style="color:#4ade80;">${escapeHtml(data.message)}</span>`;
    showToast("Workflow disparado en GitHub", escapeHtml(data.message), "ok");
    setTimeout(loadGitHubRuns, 2500);
  } else {
    $("gh-dispatch-msg").innerHTML = `<span style="color:#ff6b98;">${escapeHtml(data.error)}</span>`;
    showToast("Error disparando workflow", escapeHtml(data.error), "err");
  }
});

function setupGhPolling() {
  if (ghTimer) clearInterval(ghTimer);
  ghTimer = setInterval(() => {
    if ($("tab-github").classList.contains("active") && $("gh-autorefresh").checked) {
      loadGitHubRuns();
    }
  }, 5000);
}

// --- History & Global Search ---
function renderHistoryTable(runs) {
  const tbody = $("history-tbody");
  const q = ($("global-search")?.value || "").trim().toLowerCase();
  const filtered = q
    ? runs.filter((r) =>
        `${r.run_id} ${r.ticket_id} ${r.script_name} ${r.profile}`.toLowerCase().includes(q)
      )
    : runs;

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">No hay ejecuciones que coincidan.</td></tr>`;
    return;
  }
  tbody.innerHTML = filtered.map((r) => `
    <tr>
      <td><code>${escapeHtml(r.run_id)}</code></td>
      <td><strong>${escapeHtml(r.ticket_id)}</strong></td>
      <td>${escapeHtml(r.script_name)}</td>
      <td>${escapeHtml(r.profile)}${r.dry_run ? " (dry-run)" : ""}</td>
      <td>${escapeHtml((r.environments || []).join(", "))}</td>
      <td>${r.overall_success ? '<span class="pill pill-ok">SUCCESS</span>' : '<span class="pill pill-err">FAILED</span>'}</td>
      <td>${escapeHtml(r.started_at)}</td>
      <td class="actions-row">
        <a href="${escapeHtml(r.report_url)}" target="_blank" class="btn btn-secondary btn-sm">HTML</a>
        <a href="${escapeHtml(r.eml_url)}" class="btn btn-secondary btn-sm">.EML</a>
        <a href="${escapeHtml(r.audit_url)}" target="_blank" class="btn btn-secondary btn-sm">JSON</a>
      </td>
    </tr>
  `).join("");
}

async function loadHistory() {
  const data = await (await fetch("/api/runs")).json();
  cachedRuns = data.runs || [];
  renderHistoryTable(cachedRuns);
}

$("btn-refresh-history").addEventListener("click", loadHistory);
$("global-search").addEventListener("input", () => {
  renderHistoryTable(cachedRuns);
  if ($("global-search").value.trim() && $("tab-dashboard").classList.contains("active")) {
    switchView("history");
  }
});

// --- Load SQL Server Databases ---
async function loadDatabases() {
  try {
    const data = await (await fetch("/api/databases")).json();
    const list = $("db-options");
    if (list && data.databases) {
      list.innerHTML = data.databases
        .map((db) => `<option value="${escapeHtml(db)}"></option>`)
        .join("");
    }
    if (data.default_backup_dir && $("f-backup-dir")) {
      $("f-backup-dir").value = data.default_backup_dir;
    }
    const hint = $("db-list-hint");
    if (hint) {
      if (data.ok && data.databases.length) {
        hint.textContent = `${data.databases.length} BDs detectadas en ${data.server} (despliega o digita el nombre)`;
      } else {
        hint.textContent = "Digita el nombre de la BD objetivo";
      }
    }
  } catch {}
}

// Boot
bindControlSwitches();
loadHealthAndMeta();
loadDatabases();
loadRequests();
loadHistory();
loadMetrics();
setupGhPolling();
