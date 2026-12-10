let activeEventSource = null;
let ghSelectedRunId = null;
let ghTimer = null;

function $(id) { return document.getElementById(id); }

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text ?? "";
  return div.innerHTML;
}

// --- Tabs ---
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "history") loadHistory();
    if (btn.dataset.tab === "github") loadGitHubRuns();
  });
});

// --- Initial Status ---
async function loadHealthAndMeta() {
  try {
    const res = await fetch("/api/health");
    const data = await res.json();
    $("badge-sql").textContent = `SQL: ${data.sql_server || "local"}`;
    $("badge-sql").className = "pill pill-ok";
  } catch {
    $("badge-sql").textContent = "SQL: error";
    $("badge-sql").className = "pill pill-err";
  }

  try {
    const gh = await (await fetch("/api/github/status")).json();
    $("gh-actions-link").href = gh.actions_url;
    $("gh-repo-info").textContent = `${gh.owner}/${gh.repo}`;
    if (gh.configured) {
      $("badge-gh").textContent = `GitHub: ${gh.owner}/${gh.repo}`;
      $("badge-gh").className = "pill pill-ok";
      $("gh-setup-banner").classList.add("hidden");
    } else {
      $("badge-gh").textContent = "GitHub: sin token";
      $("badge-gh").className = "pill pill-warn";
      $("gh-setup-banner").classList.remove("hidden");
    }
  } catch {}
}

async function loadRequests() {
  const res = await fetch("/api/requests");
  const data = await res.json();
  const selects = [$("live-request"), $("gh-request")];
  for (const sel of selects) {
    const prev = sel.value;
    sel.innerHTML = "";
    for (const r of data.requests || []) {
      const opt = document.createElement("option");
      opt.value = r.request_path;
      const errTag = r.errors > 0 ? ` [BLOQUEADO: ${r.errors}]` : "";
      opt.textContent = `${r.ticket_id} — ${r.script_name || r.folder}${errTag}`;
      sel.appendChild(opt);
    }
    if (prev) sel.value = prev;
  }
}

// --- Lab Reset ---
$("btn-init-lab").addEventListener("click", async () => {
  const btn = $("btn-init-lab");
  btn.disabled = true;
  btn.textContent = "Reiniciando...";
  try {
    const res = await fetch("/api/lab/init", { method: "POST" });
    if (!res.ok) throw new Error((await res.json()).detail);
    btn.textContent = "Lab Reiniciado OK";
    setTimeout(() => { btn.textContent = "Reiniciar Lab Local"; }, 2500);
  } catch (err) {
    alert("Error reiniciando lab: " + err.message);
    btn.textContent = "Reiniciar Lab Local";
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
  $("parse-status").textContent = "Campos extraídos del correo ✓";
});

// --- Drag & Drop SQL ---
const dropzone = $("dropzone");
const fileInput = $("sql-file-input");

dropzone.addEventListener("click", () => fileInput.click());
dropzone.addEventListener("dragover", (e) => { e.preventDefault(); dropzone.classList.add("dragover"); });
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  if (e.dataTransfer.files.length) handleSqlFile(e.dataTransfer.files[0]);
});
fileInput.addEventListener("change", () => {
  if (fileInput.files.length) handleSqlFile(fileInput.files[0]);
});

async function handleSqlFile(file) {
  $("selected-file-name").textContent = `Archivo: ${file.name} (${file.size} bytes)`;
  $("f-script-name").value = file.name;
  const text = await file.text();
  $("sql-editor").value = text.replace(/^\uFEFF/, "");
  await validateCurrentSql();
}

async function validateCurrentSql() {
  const sql = $("sql-editor").value;
  if (!sql.trim()) return { ok: false, errors: 1 };
  const fd = new FormData();
  fd.append("target_database", $("f-database").value || "DbFondos");
  fd.append("sql_content", sql);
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
    ? `<span class="pill pill-err">BLOQUEADO (${data.errors} errores)</span>`
    : `<span class="pill pill-warn">ADVERTENCIAS (${data.warnings})</span>`;
  const rows = (data.findings || []).map(
    (f) => `<div class="finding-item"><strong>[${escapeHtml(f.severity)}]</strong> ${escapeHtml(f.rule)} (línea ${f.line}): ${escapeHtml(f.message)}</div>`
  ).join("");
  box.innerHTML = `${badge}<div style="margin-top:8px;">${rows}</div>`;
}

$("btn-validate-only").addEventListener("click", validateCurrentSql);

async function saveRequestAndMaybeRun(mode) {
  const ticket = $("f-ticket").value.trim();
  const sql = $("sql-editor").value;
  if (!ticket) { $("upload-feedback").textContent = "Ingresa un Ticket / Caso."; return; }
  if (!sql.trim()) { $("upload-feedback").textContent = "Carga o pega un script SQL."; return; }

  const envs = [];
  if ($("env-prd").checked) envs.push("prd");
  if ($("env-uat").checked) envs.push("uat");
  if (!envs.length) { $("upload-feedback").textContent = "Selecciona al menos un ambiente."; return; }

  const fd = new FormData();
  fd.append("ticket_id", ticket);
  fd.append("ticket_title", $("f-title").value);
  fd.append("account", $("f-account").value);
  fd.append("database", $("f-database").value);
  fd.append("environments", envs.join(","));
  fd.append("modification_type", $("f-modtype").value);
  fd.append("scheduled_time", $("f-scheduled").value);
  fd.append("requester_name", $("f-req-name").value);
  fd.append("requester_email", $("f-req-email").value);
  fd.append("cc_emails", $("f-cc").value);
  fd.append("email_subject", $("f-subject").value);
  fd.append("script_name", $("f-script-name").value || "script.sql");
  fd.append("sql_content", sql);

  const res = await fetch("/api/requests/upload", { method: "POST", body: fd });
  const data = await res.json();
  if (!res.ok) {
    $("upload-feedback").innerHTML = `<span style="color:#f87171;">Error: ${escapeHtml(data.detail)}</span>`;
    return;
  }
  renderValidationBox(data);
  await loadRequests();
  $("live-request").value = data.request_path;
  $("gh-request").value = data.request_path;
  $("upload-feedback").innerHTML = `<span style="color:#4ade80;">Solicitud guardada en <code>${escapeHtml(data.request_path)}</code></span>`;

  if (mode === "dryrun" || mode === "run") {
    document.querySelector('[data-tab="live"]').click();
    $("live-dry-run").checked = (mode === "dryrun");
    $("live-run-at").value = "";
    await startLiveExecution();
  }
}

$("btn-save-request").addEventListener("click", () => saveRequestAndMaybeRun("save"));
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

async function startLiveExecution() {
  if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
  $("live-artifacts").classList.add("hidden");
  $("live-console").textContent = "Iniciando ejecución...\n";

  const payload = {
    request_path: $("live-request").value,
    profile: $("live-profile").value,
    dry_run: $("live-dry-run").checked,
    run_at: $("live-run-at").value.trim() || null,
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

  const snap = data.snapshot;
  updateLiveBadge(snap.status);
  renderStepper(snap.steps);

  const es = new EventSource(`/api/jobs/${data.job_id}/stream`);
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
  });
}

$("btn-start-live").addEventListener("click", startLiveExecution);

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
  const res = await fetch("/api/github/runs");
  const data = await res.json();
  if (!data.ok) {
    listEl.innerHTML = `<p class="muted">${escapeHtml(data.error || "Sin conexión a GitHub.")}</p>`;
    return;
  }
  const runs = data.runs || [];
  if (!runs.length) {
    listEl.innerHTML = `<p class="muted">No hay ejecuciones de workflows todavía.</p>`;
    return;
  }
  listEl.innerHTML = runs.map((r) => `
    <div class="gh-run-card ${ghSelectedRunId === r.id ? "selected" : ""}" data-run-id="${r.id}">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
        <strong>#${r.run_number} ${escapeHtml(r.name)}</strong>
        ${ghBadge(r.status, r.conclusion)}
      </div>
      <div class="hint" style="margin-top:4px;">${escapeHtml(r.display_title)} · ${escapeHtml(r.event)} · ${escapeHtml(r.actor)}</div>
      <div class="actions-row" style="margin-top:6px;">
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
  const res = await fetch(`/api/github/runs/${runId}/jobs`);
  const data = await res.json();
  if (!data.ok) {
    $("gh-jobs-detail").innerHTML = `<p class="muted">${escapeHtml(data.error)}</p>`;
    return;
  }
  const jobsHtml = (data.jobs || []).map((j) => `
    <div class="gh-job-box">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
        <strong>${escapeHtml(j.name)}</strong>
        ${ghBadge(j.status, j.conclusion)}
      </div>
      ${(j.steps || []).map((s) => `
        <div class="gh-step-row">
          <span>${s.number}. ${escapeHtml(s.name)}</span>
          <span>${ghBadge(s.status, s.conclusion)}</span>
        </div>
      `).join("")}
    </div>
  `).join("");
  const arts = (data.artifacts || []).map((a) => `<span class="pill pill-neutral">${escapeHtml(a.name)}</span>`).join(" ");
  $("gh-jobs-detail").innerHTML = (jobsHtml || `<p class="muted">Sin jobs reportados aún.</p>`) +
    (arts ? `<div style="margin-top:8px;"><span class="hint">Artefactos:</span> ${arts}</div>` : "");
}

$("btn-gh-refresh").addEventListener("click", () => { loadHealthAndMeta(); loadGitHubRuns(); });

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
    setTimeout(loadGitHubRuns, 2500);
  } else {
    $("gh-dispatch-msg").innerHTML = `<span style="color:#f87171;">${escapeHtml(data.error)}</span>`;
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

// --- History ---
async function loadHistory() {
  const res = await fetch("/api/runs");
  const data = await res.json();
  const tbody = $("history-tbody");
  const runs = data.runs || [];
  if (!runs.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">Aún no hay ejecuciones registradas.</td></tr>`;
    return;
  }
  tbody.innerHTML = runs.map((r) => `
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

$("btn-refresh-history").addEventListener("click", loadHistory);

// Boot
loadHealthAndMeta();
loadRequests();
loadHistory();
setupGhPolling();
