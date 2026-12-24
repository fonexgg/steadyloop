const state = {
  projects: [],
  masterVersion: "",
  selectedId: null,
  detail: null,
  deploy: null,
  activeTab: "queue",
  renderedTabKey: "",
  confirmStopNow: false,
  confirmIntegrate: false,
  confirmServiceRestart: false,
  confirmCreateWorktree: false,
  busyAction: false,
  busyDeploy: false,
  pollInFlight: false,
  lastPollStartMs: 0,
  reqSeq: { selected: 0, tab: 0, commits: 0 },
  deploySig: "",
  renderSigs: {
    projects: "",
    banners: "",
    live: "",
    tabCounts: "",
    tabBody: "",
    git: "",
    commits: "",
    config: "",
  },
  reconcilePreview: null,
  installData: null,
  pollTimer: null,
  deepseekTimer: null,
  deepseek: null,
  deepseekLabel: "",
  deepseekBusy: false,
  update: null,
  updateSig: "",
  updateBusy: false,
  updateApplying: null,
  updateNotice: "",
  healthPollActive: false,
  healthPollToken: 0,
  drawerMode: null, // "item" | "commit" | "deploy" | "reconcile" | "doctor" | null
  drawerGeneration: 0,
  lastTriggerEl: null,
  // Per-view paginated query state & cached server responses
  views: {
    queue: { page: 1, pageSize: 25, q: "", data: null },
    ledger: { page: 1, pageSize: 25, kind: "all", q: "", data: null },
    dispositions: { page: 1, pageSize: 25, status: "all", q: "", data: null },
    metrics: { page: 1, pageSize: 25, q: "", data: null },
    events: { page: 1, pageSize: 50, kind: "all", q: "", data: null },
    commits: { page: 1, pageSize: 15, q: "", data: null },
    logs: { source: "worker", file: "", lines: 500, offset: 0, q: "", autoScroll: true, data: null },
  },
};

const $ = (id) => document.getElementById(id);

function pad2(n) {
  return String(n).padStart(2, "0");
}

export function formatFinnish(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms <= 0) {
    return "Not recorded";
  }
  const d = new Date(ms);
  return `${pad2(d.getDate())}.${pad2(d.getMonth() + 1)}.${d.getFullYear()} ${pad2(d.getHours())}.${pad2(d.getMinutes())}`;
}

export function formatRelative(ms, nowMs) {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms <= 0) {
    return "";
  }
  const diffSec = Math.round(((nowMs || Date.now()) - ms) / 1000);
  if (diffSec < 0) return "just now";
  if (diffSec < 60) return `${diffSec}s ago`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins} min ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 48) return `${hrs} h ${mins % 60} min ago`;
  const days = Math.floor(hrs / 24);
  return `${days} d ago`;
}

function formatDuration(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) {
    return "0s";
  }
  if (seconds < 10 && seconds > 0 && seconds !== Math.floor(seconds)) {
    return `${seconds.toFixed(1)}s`;
  }
  const s = Math.floor(seconds);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function formatLastError(le) {
  if (!le || typeof le !== "object") return "";
  const parts = [];
  if (le.stage) parts.push(`stage ${le.stage}`);
  const reason = le.reason || le.detail || le.message || "";
  if (reason) parts.push(String(reason));
  if (le.time_ms) parts.push(formatFinnish(le.time_ms));
  return parts.join(" · ");
}

function esc(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function debounce(fn, ms = 220) {
  let timer = null;
  return (...args) => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

function runStateLabel(runState) {
  const map = {
    running: "Running",
    pausing: "Pausing",
    paused: "Paused",
    resuming: "Resuming",
    stopping: "Stopping",
    restarting: "Restarting gracefully",
    halted: "Halted",
    idle: "Idle",
    error: "Controller error",
    unconfigured: "Not configured",
  };
  return map[runState] || runState;
}

function showAlert(kind, message) {
  const box = $("global-alert");
  if (!message) {
    box.hidden = true;
    box.innerHTML = "";
    box.className = "alert-strip";
    return;
  }
  box.hidden = false;
  box.className = `alert-strip ${kind === "error" ? "alert-error" : "alert-ok"}`;
  box.innerHTML = `<span>${esc(message)}</span><button type="button" class="btn btn-ghost btn-sm" id="btn-dismiss-alert">Dismiss</button>`;
  $("btn-dismiss-alert").addEventListener("click", () => showAlert("", ""));
}

function setDrawerAlert(message) {
  const box = $("drawer-alert");
  if (!box) return;
  if (!message) {
    box.hidden = true;
    box.textContent = "";
    box.className = "alert-strip";
    return;
  }
  box.hidden = false;
  box.className = "alert-strip alert-error";
  box.innerHTML = `<span>${esc(message)}</span>`;
}

function clearDrawerAlert() {
  setDrawerAlert("");
}

function reportError(message) {
  if (state.drawerMode && !$("drawer-backdrop").hidden) {
    setDrawerAlert(message);
    return;
  }
  showAlert("error", message);
}

function captureMutationScope() {
  const projectId = state.selectedId;
  const generation = state.drawerGeneration;
  const mode = state.drawerMode;
  const hadDrawer = Boolean(mode && !$("drawer-backdrop").hidden);
  const drawerCurrent = () => hadDrawer && drawerRequestIsCurrent(generation, mode, projectId);
  return {
    projectId,
    mode,
    projectCurrent: () => state.selectedId === projectId,
    drawerCurrent,
  };
}

function reportMutationError(scope, message) {
  if (scope.drawerCurrent()) {
    setDrawerAlert(message);
  } else if (scope.projectCurrent()) {
    showAlert("error", message);
  }
}

function stableSig(value) {
  return JSON.stringify(value, (k, v) => (k === "server_now" ? undefined : v));
}

function resetRenderSigs() {
  state.renderSigs.banners = "";
  state.renderSigs.live = "";
  state.renderSigs.tabCounts = "";
  state.renderSigs.tabBody = "";
  state.renderSigs.git = "";
  state.renderSigs.commits = "";
  state.renderSigs.config = "";
}

async function apiFetch(url, options = {}) {
  const { timeoutMs = 10000, headers, signal: externalSignal, ...rest } = options;
  const controller = !externalSignal && typeof AbortController !== "undefined" ? new AbortController() : null;
  let timer = null;
  if (controller && timeoutMs > 0) {
    timer = setTimeout(() => controller.abort(), timeoutMs);
  }
  let res;
  try {
    res = await fetch(url, {
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...(headers || {}) },
      ...(controller ? { signal: controller.signal } : {}),
      ...(externalSignal ? { signal: externalSignal } : {}),
      ...rest,
    });
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`);
    }
    throw err;
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
  let payload = null;
  let parseError = null;
  try {
    payload = await res.json();
  } catch (err) {
    parseError = err;
  }
  if (!res.ok) {
    throw new Error((payload && payload.error) || `Request failed (${res.status})`);
  }
  if (res.status === 204) return null;
  if (parseError) {
    throw new Error(`Request failed: body is not valid JSON (${res.status})`);
  }
  if (payload === null) {
    throw new Error("Request failed: expected a JSON object, got null");
  }
  if (typeof payload !== "object" || Array.isArray(payload)) {
    const kind = Array.isArray(payload) ? "array" : typeof payload;
    throw new Error(`Request failed: expected a JSON object, got ${kind}`);
  }
  return payload;
}

function setTheme(theme) {
  const next = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try {
    localStorage.setItem("steadyloop_theme", next);
  } catch {
    // Ignore storage errors in private browsing.
  }
  $("btn-theme").textContent = next === "dark" ? "Light" : "Dark";
}

function initTheme() {
  let saved = "dark";
  try {
    saved = localStorage.getItem("steadyloop_theme") || "dark";
  } catch {
    saved = "dark";
  }
  setTheme(saved);
}

function formatCountdown(ms) {
  const totalMinutes = Math.max(0, Math.ceil(ms / 60000));
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`;
}

function deepseekRemainingMs(ds) {
  if (!ds || typeof ds.next_change_ms !== "number" || typeof ds.now_ms !== "number") return 0;
  const elapsed = Date.now() - (ds.fetchedAtMs || Date.now());
  return ds.next_change_ms - (ds.now_ms + elapsed);
}

function renderDeepSeek() {
  const btn = $("btn-deepseek");
  if (!btn) return;
  const ds = state.deepseek;
  if (!ds) return;
  btn.setAttribute("aria-pressed", ds.guard_enabled ? "true" : "false");
  let label;
  let dsState;
  if (!ds.guard_enabled) {
    label = "DeepSeek check off";
    dsState = "disabled";
  } else {
    const wait = formatCountdown(deepseekRemainingMs(ds));
    if (ds.peak) {
      label = `DeepSeek peak x2 - off-peak in ${wait}`;
      dsState = "peak";
    } else {
      label = `DeepSeek off-peak x0.5 - peak in ${wait}`;
      dsState = "offpeak";
    }
  }
  btn.dataset.state = dsState;
  if (label !== state.deepseekLabel) {
    state.deepseekLabel = label;
    btn.textContent = label;
  }
}

async function toggleDeepSeekGuard() {
  if (state.deepseekBusy) return;
  const enabled = state.deepseek ? !state.deepseek.guard_enabled : false;
  state.deepseekBusy = true;
  try {
    const res = await apiFetch("/api/deepseek/guard", {
      method: "POST",
      body: JSON.stringify({ enabled }),
    });
    if (res && typeof res.now_ms === "number") {
      state.deepseek = { ...res, fetchedAtMs: Date.now() };
      renderDeepSeek();
    }
  } catch (err) {
    reportError(err.message);
  } finally {
    state.deepseekBusy = false;
  }
}

function parseSemverJs(text) {
  const match = /^v?(\d+)\.(\d+)\.(\d+)$/.exec(String(text || "").trim());
  if (!match) return null;
  return [Number(match[1]), Number(match[2]), Number(match[3])];
}

function semverGte(a, b) {
  const pa = parseSemverJs(a);
  const pb = parseSemverJs(b);
  if (!pa || !pb) return false;
  for (let i = 0; i < 3; i += 1) {
    if (pa[i] > pb[i]) return true;
    if (pa[i] < pb[i]) return false;
  }
  return true;
}

function renderUpdate() {
  const box = $("update-area");
  if (!box) return;
  const u = state.update;
  const sig = stableSig({
    u,
    applying: state.updateApplying,
    busy: state.updateBusy,
    notice: state.updateNotice,
  });
  if (sig === state.updateSig) return;
  state.updateSig = sig;
  box.innerHTML = "";

  const addText = (text, cls = "update-text", title = "") => {
    const span = document.createElement("span");
    span.className = cls;
    span.textContent = text;
    if (title) span.title = title;
    box.appendChild(span);
  };
  const addButton = (label, cls, action, { disabled = false, title = "" } = {}) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `btn ${cls}`;
    btn.textContent = label;
    btn.dataset.updateAction = action;
    btn.disabled = disabled;
    if (title) btn.title = title;
    box.appendChild(btn);
  };

  const job = u && u.job ? u.job : null;
  const activeTarget = state.updateApplying || (job && ["applying", "restarting"].includes(job.state) ? job.target : null);
  if (activeTarget) {
    const verb = state.updateApplying || (job && job.state === "restarting") ? "restarting" : "applying";
    addText(`Updating to v${activeTarget} — ${verb}…`);
    addButton(`Updating to v${activeTarget}…`, "btn-primary btn-sm", "apply", { disabled: true });
    return;
  }
  if (state.updateNotice) {
    addText(state.updateNotice, "update-text update-error");
  }
  if (state.updateBusy || (u && u.state === "checking")) {
    addText("Checking for updates…");
    return;
  }
  if (!u) {
    addText("Update check pending");
    return;
  }
  if (u.update_available && u.latest_version) {
    const title = u.blocked_reason || u.release_title || `Update SteadyLoop master to v${u.latest_version}`;
    addButton(`Update to v${u.latest_version}`, "btn-primary btn-sm", "apply", { title });
    addText(`SteadyLoop v${u.current_version} → v${u.latest_version}`, "update-text", u.error || "");
    return;
  }
  if (u.latest_version && parseSemverJs(u.latest_version) && parseSemverJs(u.current_version)) {
    const checked = u.checked_ms ? ` · checked ${formatFinnish(u.checked_ms)}` : "";
    addText(`SteadyLoop up to date${checked}`, "update-text", u.error || u.release_title || "");
    addButton("Check now", "btn-ghost btn-sm", "check", { title: u.release_url || "Check GitHub Releases now" });
    return;
  }
  if (u.error) {
    addText("Update check failed", "update-text", u.error);
  } else {
    addText("Update check pending");
  }
  addButton("Check now", "btn-ghost btn-sm", "check", { title: u.error || "Check GitHub Releases now" });
}

async function pollUpdateRestart(target) {
  if (state.healthPollActive) return;
  state.healthPollActive = true;
  const token = ++state.healthPollToken;
  const deadline = Date.now() + 60000;
  try {
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      if (token !== state.healthPollToken) return;
      let health = null;
      try {
        health = await apiFetch("/api/health", { timeoutMs: 2000 });
      } catch {
        health = null;
      }
      if (health && parseSemverJs(health.version) && semverGte(health.version, target)) {
        window.location.reload();
        return;
      }
    }
    if (token !== state.healthPollToken) return;
    state.updateApplying = null;
    state.updateNotice = `Update to v${target} did not restart the Cockpit in time`;
    showAlert("error", state.updateNotice);
    renderUpdate();
    refreshAll();
  } finally {
    if (token === state.healthPollToken) state.healthPollActive = false;
  }
}

async function checkUpdatesNow() {
  if (state.updateBusy) return;
  state.updateBusy = true;
  state.updateNotice = "";
  renderUpdate();
  try {
    const res = await apiFetch("/api/update/check", {
      method: "POST",
      body: JSON.stringify({ force: true }),
      timeoutMs: 15000,
    });
    state.update = res;
  } catch (err) {
    state.updateNotice = err.message;
  } finally {
    state.updateBusy = false;
    renderUpdate();
  }
}

async function applyMasterUpdate() {
  const u = state.update;
  if (!u || !u.update_available || !u.latest_version || state.updateBusy) return;
  const target = u.latest_version;
  state.updateBusy = true;
  state.updateNotice = "";
  renderUpdate();
  try {
    await apiFetch("/api/update/apply", {
      method: "POST",
      body: JSON.stringify({ version: target }),
      timeoutMs: 45000,
    });
    state.updateBusy = false;
    state.updateApplying = target;
    renderUpdate();
    pollUpdateRestart(target);
  } catch (err) {
    state.updateBusy = false;
    state.updateNotice = err.message;
    showAlert("error", err.message);
    renderUpdate();
  }
}

function resetViewsForProject() {
  state.renderedTabKey = "";
  state.deploy = null;
  resetRenderSigs();
  state.views.queue = { page: 1, pageSize: 25, q: "", data: null };
  state.views.ledger = { page: 1, pageSize: 25, kind: "all", q: "", data: null };
  state.views.dispositions = { page: 1, pageSize: 25, status: "all", q: "", data: null };
  state.views.metrics = { page: 1, pageSize: 25, q: "", data: null };
  state.views.events = { page: 1, pageSize: 50, kind: "all", q: "", data: null };
  state.views.commits = { page: 1, pageSize: 15, q: "", data: null };
  state.views.logs = { source: "worker", file: "", lines: 500, offset: 0, q: "", autoScroll: true, data: null };
  for (const view of Object.values(state.views)) {
    view.data = null;
    view.error = null;
  }
  const cSearch = $("commits-search");
  if (cSearch) cSearch.value = "";
}

function invalidateDrawer() {
  state.drawerGeneration += 1;
  state.drawerMode = null;
  $("drawer-backdrop").hidden = true;
  clearDrawerAlert();
}

function clearSelectedProjectView() {
  state.detail = null;
  state.reqSeq.selected += 1;
  state.reqSeq.tab += 1;
  state.reqSeq.commits += 1;
  invalidateDrawer();
  $("loading-view").hidden = false;
  $("cockpit").hidden = true;
  $("error-view").hidden = true;
  $("empty-view").hidden = true;
  $("project-heading").textContent = "";
  $("project-submeta").textContent = "";
  $("control-bar").innerHTML = "";
  $("worktree-actions").innerHTML = "";
  $("now-card").innerHTML = "";
  $("transition-banner").hidden = true;
  $("halt-banner").hidden = true;
  $("sync-meta").textContent = "Loading...";
}

function showFatalError(message) {
  state.detail = null;
  $("loading-view").hidden = true;
  $("cockpit").hidden = true;
  $("empty-view").hidden = true;
  $("error-view").hidden = false;
  $("error-view-detail").textContent = message;
  $("sync-meta").textContent = "Load failed";
}

function renderProjectNav() {
  const sig = stableSig({ selected: state.selectedId, projects: state.projects });
  if (sig === state.renderSigs.projects) return;
  state.renderSigs.projects = sig;

  const tabs = $("project-tabs");
  const select = $("project-select");
  tabs.innerHTML = "";
  select.innerHTML = "";

  for (const proj of state.projects) {
    const selected = proj.id === state.selectedId;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.role = "tab";
    btn.className = "proj-tab";
    btn.setAttribute("aria-selected", selected ? "true" : "false");
    const doneTotal = proj.problems_done + proj.ideas_done;
    const behind = proj.outdated ? `behind master v${proj.master_version}` : "";
    btn.innerHTML = `<span class="dot dot-${esc(proj.run_state)}" aria-hidden="true"></span><span>${esc(proj.name)}</span>${proj.outdated ? `<span class="proj-tab-behind" title="${esc(behind)}">behind</span>` : ""}<span class="proj-tab-count">${doneTotal}</span>`;
    btn.title = `${proj.name}: ${runStateLabel(proj.run_state)} (v${proj.version})${proj.outdated ? ` — ${behind}` : ""}`;
    btn.addEventListener("click", () => selectProject(proj.id));
    tabs.appendChild(btn);

    const opt = document.createElement("option");
    opt.value = proj.id;
    opt.textContent = `${proj.name}${proj.outdated ? " (behind)" : ""} (${runStateLabel(proj.run_state)}, ${doneTotal} done)`;
    opt.selected = selected;
    select.appendChild(opt);
  }
}

function selectProject(projectId) {
  if (state.selectedId === projectId && state.detail) return;
  clearSelectedProjectView();
  state.selectedId = projectId;
  state.confirmStopNow = false;
  state.confirmIntegrate = false;
  state.confirmServiceRestart = false;
  state.confirmCreateWorktree = false;
  state.reconcilePreview = null;
  state.deploySig = "";
  resetViewsForProject();
  const url = new URL(window.location.href);
  url.searchParams.set("project", projectId);
  history.replaceState(null, "", url.toString());
  renderProjectNav();
  refreshSelected();
}

function renderBanners(d) {
  const haltBanner = $("halt-banner");
  const transBanner = $("transition-banner");
  const rt = d.runtime;
  const dep = d.deploy || {};
  const activeJob = dep.active_job;
  const recentRestartErr = Boolean(
    rt.restart_job && rt.restart_job.state === "error" && rt.restart_job.finished_ms && (d.server_now - rt.restart_job.finished_ms) < 60000,
  );
  const sig = stableSig({
    halted: rt.halted,
    run_state: rt.run_state,
    stop_immediate: rt.stop_immediate,
    pause_owner: rt.pause_owner,
    pause_error: rt.pause_error,
    last_error: rt.last_error,
    restart_job: rt.restart_job,
    active_job: activeJob,
    recentRestartErr,
  });
  if (sig === state.renderSigs.banners) return;
  state.renderSigs.banners = sig;

  if (rt.halted && rt.run_state === "halted") {
    haltBanner.hidden = false;
    const reconcileHint = /Git HEAD changed outside the controller|reconcile/i.test(String(rt.halted || ""));
    $("btn-preview-reconcile").hidden = !reconcileHint;
    const haltDetail = rt.last_error ? `${rt.halted} · ${formatLastError(rt.last_error)}` : rt.halted;
    $("halt-detail").textContent = haltDetail;
  } else {
    haltBanner.hidden = true;
    $("btn-preview-reconcile").hidden = true;
  }

  if (rt.run_state === "error") {
    transBanner.hidden = false;
    transBanner.textContent = `Controller pause error: ${rt.pause_error || "invalid pause state"}. Inspect the controller before retrying; no automatic resume was attempted.`;
  } else if (rt.run_state === "pausing") {
    transBanner.hidden = false;
    transBanner.textContent = `Pause requested by ${rt.pause_owner || "operator"}. Finishing the active phase and saving the checkpoint; waiting without exiting so the same run can resume.`;
  } else if (rt.run_state === "paused") {
    transBanner.hidden = false;
    transBanner.textContent = `Paused by ${rt.pause_owner || "operator"}. Checkpoint saved; the same controller remains alive and retains its run locks.`;
  } else if (rt.run_state === "resuming") {
    transBanner.hidden = false;
    transBanner.textContent = "Resuming the paused run; waiting for the controller to continue from its saved phase boundary.";
  } else if (rt.run_state === "stopping") {
    transBanner.hidden = false;
    transBanner.textContent = rt.stop_immediate
      ? "Stop requested. Interrupting the active worker, saving the checkpoint, and exiting now."
      : "Stop requested. Controller will finish the current phase, save the checkpoint, and exit cleanly.";
  } else if (activeJob && activeJob.status === "running") {
    transBanner.hidden = false;
    transBanner.innerHTML = `
      <div class="banner-row">
        <span><strong>Shipping to live:</strong> ${esc(activeJob.message || "Running pipeline...")}</span>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-open-live-deploy">View release progress</button>
      </div>
    `;
    $("btn-open-live-deploy").addEventListener("click", (ev) => openDeployDrawer(ev.currentTarget));
  } else if (rt.run_state === "restarting" && rt.restart_job) {
    transBanner.hidden = false;
    transBanner.textContent = `Restarting gracefully: ${rt.restart_job.message}`;
  } else if (rt.restart_job && rt.restart_job.state === "error" && rt.restart_job.finished_ms && (d.server_now - rt.restart_job.finished_ms) < 60000) {
    transBanner.hidden = false;
    transBanner.textContent = `Last restart note: ${rt.restart_job.message}`;
  } else {
    transBanner.hidden = true;
  }
}

function appendControlButton(bar, label, className, action, { disabled = false, title = "" } = {}) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = `btn ${className}`;
  btn.textContent = label;
  btn.disabled = disabled;
  if (title) btn.title = title;
  btn.addEventListener("click", () => sendControl(action));
  bar.appendChild(btn);
  return btn;
}

function renderControls(d) {
  const bar = $("control-bar");
  const rt = d.runtime;
  const rs = rt.run_state;
  const busy = state.busyAction;
  bar.innerHTML = "";

  if (rs === "running") {
    const pauseBtn = document.createElement("button");
    pauseBtn.type = "button";
    pauseBtn.className = "btn btn-secondary";
    pauseBtn.textContent = "Pause";
    pauseBtn.title = "Finish the current phase, save the checkpoint, and wait without exiting; then resume the same run";
    pauseBtn.disabled = busy;
    pauseBtn.addEventListener("click", () => sendControl("pause"));
    bar.appendChild(pauseBtn);

    const stopBtn = document.createElement("button");
    stopBtn.type = "button";
    stopBtn.className = "btn btn-danger-outline";
    stopBtn.textContent = "Stop";
    stopBtn.title = "Finish the current phase, save the checkpoint, and exit the controller";
    stopBtn.disabled = busy;
    stopBtn.addEventListener("click", () => sendControl("stop"));
    bar.appendChild(stopBtn);

    const restartBtn = document.createElement("button");
    restartBtn.type = "button";
    restartBtn.className = "btn btn-secondary";
    restartBtn.textContent = "Restart";
    restartBtn.title = "Wait for active phase to finish, then start watch mode again";
    restartBtn.disabled = busy;
    restartBtn.addEventListener("click", () => sendControl("restart"));
    bar.appendChild(restartBtn);

    if (state.confirmStopNow) {
      const confirmBtn = document.createElement("button");
      confirmBtn.type = "button";
      confirmBtn.className = "btn btn-danger";
      confirmBtn.textContent = "Confirm stop now";
      confirmBtn.disabled = busy;
      confirmBtn.addEventListener("click", () => {
        state.confirmStopNow = false;
        sendControl("stop_now");
      });
      bar.appendChild(confirmBtn);

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn btn-ghost";
      cancelBtn.textContent = "Cancel";
      cancelBtn.addEventListener("click", () => {
        state.confirmStopNow = false;
        renderControls(state.detail);
      });
      bar.appendChild(cancelBtn);
    } else {
      const stopNowBtn = document.createElement("button");
      stopNowBtn.type = "button";
      stopNowBtn.className = "btn btn-danger-outline";
      stopNowBtn.textContent = "Stop now";
      stopNowBtn.title = "Interrupt the active worker and cancel its Hermes gateway session immediately";
      stopNowBtn.disabled = busy;
      stopNowBtn.addEventListener("click", () => {
        state.confirmStopNow = true;
        renderControls(state.detail);
      });
      bar.appendChild(stopNowBtn);
    }
  } else if (rs === "pausing" || rs === "paused") {
    appendControlButton(bar, "Resume", "btn-primary", "resume", {
      disabled: busy,
      title: "Resume the same controller run from its saved checkpoint",
    });
    appendControlButton(bar, "Stop", "btn-danger-outline", "stop", {
      disabled: busy,
      title: "Exit the controller after preserving its checkpoint",
    });
    appendControlButton(bar, "Stop now", "btn-danger-outline", "stop_now", {
      disabled: busy,
      title: "Interrupt the controller and save its checkpoint immediately",
    });
  } else if (rs === "resuming") {
    const label = document.createElement("span");
    label.className = "muted-meta";
    label.textContent = "Resuming the same run...";
    bar.appendChild(label);
    appendControlButton(bar, "Stop", "btn-danger-outline", "stop", { disabled: busy });
    appendControlButton(bar, "Stop now", "btn-danger-outline", "stop_now", { disabled: busy });
  } else if (rs === "error") {
    const error = document.createElement("span");
    error.className = "form-error";
    error.textContent = rt.pause_error || "Controller pause state is invalid; inspect it before retrying.";
    bar.appendChild(error);
    appendControlButton(bar, "Stop now", "btn-danger-outline", "stop_now", { disabled: busy });
  } else if (rs === "stopping") {
    const stopNowBtn = document.createElement("button");
    stopNowBtn.type = "button";
    stopNowBtn.className = "btn btn-danger-outline";
    stopNowBtn.textContent = "Force stop now";
    stopNowBtn.disabled = busy || rt.stop_immediate;
    stopNowBtn.addEventListener("click", () => sendControl("stop_now"));
    bar.appendChild(stopNowBtn);
  } else if (rs === "restarting") {
    const label = document.createElement("span");
    label.className = "muted-meta";
    label.textContent = "Waiting for clean restart...";
    bar.appendChild(label);
  } else if (rs === "idle") {
    const startWatch = document.createElement("button");
    startWatch.type = "button";
    startWatch.className = "btn btn-primary";
    startWatch.textContent = "Start watch";
    startWatch.title = "Start continuous loop in background (--watch)";
    startWatch.disabled = busy;
    startWatch.addEventListener("click", () => sendControl("start"));
    bar.appendChild(startWatch);

    const startOnce = document.createElement("button");
    startOnce.type = "button";
    startOnce.className = "btn btn-secondary";
    startOnce.textContent = "Run once";
    startOnce.title = "Drain queue and run one audit pass, then stop";
    startOnce.disabled = busy;
    startOnce.addEventListener("click", () => sendControl("start_once"));
    bar.appendChild(startOnce);
  } else if (rs === "unconfigured") {
    const note = document.createElement("span");
    note.className = "muted-meta";
    note.textContent = "Run loop/run.py setup before starting.";
    bar.appendChild(note);
  }
}

function renderLivePanel(d) {
  const p = d.project;
  const rt = d.runtime;
  const c = d.counts;
  const g = d.git;

  const sig = stableSig({
    p: { name: p.name, version: p.version, master_version: p.master_version, outdated: p.outdated },
    rt,
    c,
    wsMode: g.workspace_mode,
    ahead: g.ahead_of_origin,
    dr: d.config.discovery_round,
    busy: state.busyAction,
    confirmStop: state.confirmStopNow,
  });
  if (sig === state.renderSigs.live) return;
  state.renderSigs.live = sig;

  $("project-heading").textContent = p.name;

  const subParts = [
    `<span class="state-label st-${esc(rt.run_state)}"><span class="dot dot-${esc(rt.run_state)}" aria-hidden="true"></span>${esc(runStateLabel(rt.run_state))}</span>`,
    `<span class="mono">v${esc(p.version)}</span>`,
  ];
  if (p.outdated) {
    subParts.push(`<span class="outdated-note">Behind master v${esc(p.master_version)}</span>`);
    const canUpgrade = !["running", "pausing", "paused", "resuming", "stopping", "restarting", "error"].includes(rt.run_state);
    subParts.push(
      `<button type="button" class="btn btn-secondary btn-sm" id="btn-upgrade-project"${canUpgrade ? "" : " disabled"} title="${canUpgrade ? "Back up SQLite state, then upgrade this copy to the master release" : "Stop the controller before upgrading"}">Upgrade to v${esc(p.master_version)}</button>`,
    );
  }
  if (rt.pid) {
    subParts.push(`<span class="mono">PID ${rt.pid}</span>`);
  }
  if (rt.started_ms) {
    subParts.push(`<span title="${esc(formatRelative(rt.started_ms, d.server_now))}">Started ${esc(formatFinnish(rt.started_ms))}</span>`);
  }
  $("project-submeta").innerHTML = subParts.join("");
  const upgradeBtn = $("btn-upgrade-project");
  if (upgradeBtn) {
    upgradeBtn.addEventListener("click", () => sendUpgrade());
  }

  renderControls(d);

  const nowEl = $("now-card");
  const inf = rt.inflight;
  if (rt.run_state === "error") {
    nowEl.innerHTML = `
      <div class="now-row-top"><div class="now-phase">Controller pause error</div></div>
      <p class="now-item-title form-error">${esc(rt.pause_error || "Invalid pause state; inspect the controller before retrying.")}</p>
      <p class="wt-hint">No automatic resume was attempted. The checkpoint and controller require manual inspection.</p>
    `;
  } else if (["pausing", "paused", "resuming"].includes(rt.run_state)) {
    const pauseCopy = {
      pausing: ["Pause requested", "Finishing the active phase and saving the checkpoint; waiting without exiting."],
      paused: ["Controller paused", "Checkpoint saved. The same controller and run locks remain alive while idle."],
      resuming: ["Resuming paused run", "The same controller is continuing from its saved phase boundary."],
    }[rt.run_state];
    nowEl.innerHTML = `
      <div class="now-row-top">
        <div class="now-phase">${esc(pauseCopy[0])}</div>
        ${rt.pid ? `<div class="now-elapsed mono">PID ${esc(rt.pid)}</div>` : ""}
      </div>
      <p class="now-item-title">${esc(pauseCopy[1])}</p>
      <div class="now-telemetry"><span><strong>Pause owner:</strong> ${esc(rt.pause_owner || "operator")}</span></div>
    `;
  } else if (rt.run_state === "running" || rt.run_state === "stopping") {
    const stageText = rt.stage || "starting";
    const item = rt.active_item;
    const itemHeading = item
      ? `${item.label} (${item.kind}, ${item.priority}): ${item.title}`
      : stageText === "discover"
        ? `Auditing next slice in ${d.config.discovery_round ? "paired problem + idea round" : "discovery"} mode`
        : "Advancing controller checkpoint";
    const model = inf && inf.agent ? [inf.agent.provider, inf.agent.model, inf.agent.reasoning ? `reasoning ${inf.agent.reasoning}` : ""].filter(Boolean).join(" / ") : "";
    const elapsed = inf && typeof inf.elapsed_seconds === "number" ? formatDuration(inf.elapsed_seconds) : "";
    const tools = inf ? `${inf.tool_calls || 0} tool calls` : "";
    const lastTool = inf && inf.last_tool ? inf.last_tool : "waiting for tool output";

    nowEl.innerHTML = `
      <div class="now-row-top">
        <div class="now-phase">Current phase: <span class="now-phase-stage">${esc(stageText)}</span></div>
        <div class="now-elapsed">${esc(elapsed)}</div>
      </div>
      <p class="now-item-title">${esc(itemHeading)}</p>
      <div class="now-telemetry">
        ${tools ? `<span><strong>Activity:</strong> ${esc(tools)}</span>` : ""}
        ${inf ? `<span><strong>Last tool:</strong> <span class="mono">${esc(lastTool)}</span></span>` : ""}
        ${model ? `<span><strong>Worker:</strong> <span class="mono">${esc(model)}</span></span>` : ""}
        ${item && item.area ? `<span><strong>Area:</strong> <span class="mono">${esc(item.area)}</span></span>` : ""}
      </div>
    `;
  } else if (rt.last_run) {
    const lr = rt.last_run;
    const when = lr.finished_ms ? formatFinnish(lr.finished_ms) : (lr.started_ms ? formatFinnish(lr.started_ms) : "Not recorded");
    const rel = lr.finished_ms ? formatRelative(lr.finished_ms, d.server_now) : "";
    nowEl.innerHTML = `
      <div class="now-row-top">
        <div class="now-phase">Last run: <span class="now-phase-stage">${esc(lr.outcome || "finished")}</span></div>
        <div class="now-elapsed" title="${esc(rel)}">${esc(when)}</div>
      </div>
      <p class="now-item-title">${esc(lr.detail || "No detail recorded.")}</p>
      ${rt.last_audit ? `<div class="now-telemetry"><span><strong>Last audit:</strong> ${esc(rt.last_audit.mode || rt.last_audit.topic || "audit")}${rt.last_audit.slice ? ` on <span class="mono">${esc(rt.last_audit.slice)}</span>` : ""} (${rt.last_audit.findings_count} ${rt.last_audit.findings_count === 1 ? "finding" : "findings"})</span></div>` : ""}
      ${rt.last_error ? `<div class="now-telemetry"><span><strong>Last error:</strong> ${esc(formatLastError(rt.last_error))}</span></div>` : ""}
    `;
  } else {
    nowEl.innerHTML = `
      <div class="now-row-top">
        <div class="now-phase">No active run</div>
      </div>
      <p class="now-item-title">Start watch mode to ${d.config.discovery_round ? `discover ${d.config.discovery_round.problems ?? 1} problem${(d.config.discovery_round.problems ?? 1) === 1 ? "" : "s"} and ${d.config.discovery_round.ideas ?? 1} improvement${(d.config.discovery_round.ideas ?? 1) === 1 ? "" : "s"} per round` : "run discovery and verification passes"}, or queue a specific item first.</p>
      ${rt.last_error ? `<div class="now-telemetry"><span><strong>Last error:</strong> ${esc(formatLastError(rt.last_error))}</span></div>` : ""}
    `;
  }

  const openTotal = c.problems_open + c.ideas_open;
  const aheadLabel = g.workspace_mode === "isolated" ? "Ahead of main" : "Verified commits";
  const aheadVal = g.workspace_mode === "isolated" ? g.ahead_of_origin : c.verified_commits;

  $("stats-strip").innerHTML = `
    <div class="stat-cell">
      <div class="stat-val val-ok">${c.problems_done}</div>
      <div class="stat-lbl">Problems solved</div>
    </div>
    <div class="stat-cell">
      <div class="stat-val val-accent">${c.ideas_done}</div>
      <div class="stat-lbl">Ideas done</div>
    </div>
    <div class="stat-cell">
      <div class="stat-val">${openTotal}</div>
      <div class="stat-lbl">Open queue</div>
    </div>
    <div class="stat-cell">
      <div class="stat-val ${c.blocked > 0 ? "val-bad" : ""}">${c.blocked}</div>
      <div class="stat-lbl">Blocked</div>
    </div>
    <div class="stat-cell">
      <div class="stat-val ${aheadVal > 0 ? "val-ok" : ""}">${aheadVal}</div>
      <div class="stat-lbl">${esc(aheadLabel)}</div>
    </div>
  `;
}

/* Reusable pagination bar */
function mountPager(container, { page, totalPages, total, pageSize, pageSizes, compact, onPage, onPageSize }) {
  container.innerHTML = "";
  if (total === 0 && page === 1) {
    container.innerHTML = `<span class="pager-status">0 results</span>`;
    return;
  }
  const from = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const to = Math.min(total, page * pageSize);

  const status = document.createElement("span");
  status.className = "pager-status";
  status.textContent = `Showing ${from}–${to} of ${total}`;
  container.appendChild(status);

  const controls = document.createElement("div");
  controls.className = "pager-controls";

  if (!compact && pageSizes && pageSizes.length) {
    const sel = document.createElement("select");
    sel.className = "input select-inline";
    sel.setAttribute("aria-label", "Items per page");
    for (const sz of pageSizes) {
      const opt = document.createElement("option");
      opt.value = String(sz);
      opt.textContent = `${sz} / page`;
      opt.selected = sz === pageSize;
      sel.appendChild(opt);
    }
    sel.addEventListener("change", () => onPageSize(Number(sel.value)));
    controls.appendChild(sel);
  }

  const mkBtn = (label, targetPage, disabled) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn btn-ghost btn-sm";
    b.textContent = label;
    b.disabled = disabled;
    b.addEventListener("click", () => onPage(targetPage));
    return b;
  };

  if (!compact && totalPages > 2) {
    controls.appendChild(mkBtn("First", 1, page <= 1));
  }
  controls.appendChild(mkBtn("Prev", Math.max(1, page - 1), page <= 1));

  const pageLabel = document.createElement("span");
  pageLabel.className = "mono muted-meta";
  pageLabel.textContent = `${page} / ${totalPages}`;
  controls.appendChild(pageLabel);

  controls.appendChild(mkBtn("Next", Math.min(totalPages, page + 1), page >= totalPages));
  if (!compact && totalPages > 2) {
    controls.appendChild(mkBtn("Last", totalPages, page >= totalPages));
  }

  container.appendChild(controls);
}

function renderItemRows(items, emptyTitle, emptyDesc, nowMs) {
  if (!items.length) {
    return `<p class="empty-note"><strong>${esc(emptyTitle)}</strong> ${esc(emptyDesc)}</p>`;
  }
  const rows = items.map((it) => {
    const stamp = formatFinnish(it.updated_ms);
    const rel = formatRelative(it.updated_ms, nowMs);
    const revPart = it.revision ? `<span class="mono">${esc(it.revision)}</span>` : "";
    const blockPart = it.blocker_kind ? `<span>blocker: ${esc(it.blocker_kind)}</span>` : "";
    const attPart = it.attempts > 0 ? `<span>attempts: ${it.attempts}</span>` : "";
    return `
      <button type="button" class="item-row" data-item-label="${esc(it.label)}">
        <div class="item-id-col">
          <span class="item-label">${esc(it.label)}</span>
          <span class="item-kind-${esc(it.kind)}">${esc(it.kind)} · ${esc(it.priority)}</span>
        </div>
        <div class="item-main-col">
          <div class="item-title">${esc(it.title)}</div>
          <div class="item-meta">
            <span class="mono">${esc(it.area)}</span>
            ${revPart}${attPart}${blockPart}
          </div>
        </div>
        <div class="item-status-col">
          <span class="status-word sw-${esc(it.status)}">${esc(it.status)}</span>
          <span class="item-time" title="${esc(rel)}">${esc(stamp)}</span>
        </div>
      </button>
    `;
  });
  return `<div class="item-list">${rows.join("")}</div>`;
}

function updateTabCounts(d) {
  const openCount = d.counts.problems_open + d.counts.ideas_open;
  const doneCount = d.counts.problems_done + d.counts.ideas_done;
  const dispCount = d.counts.blocked + d.counts.dismissed + d.counts.duplicate + d.counts.deferred;
  const counts = {
    queue: openCount,
    ledger: doneCount,
    dispositions: dispCount,
    metrics: d.counts.slices_total,
    events: d.counts.events_total,
  };
  const sig = stableSig({ tab: state.activeTab, counts });
  if (sig === state.renderSigs.tabCounts) return false;
  state.renderSigs.tabCounts = sig;
  for (const btn of $("work-tabs").querySelectorAll(".tab-btn")) {
    const key = btn.dataset.tab;
    btn.setAttribute("aria-selected", key === state.activeTab ? "true" : "false");
    const baseText = {
      queue: "Queue",
      ledger: "Done ledger",
      dispositions: "Blocked & dismissed",
      logs: "Live logs",
      metrics: "Coverage & metrics",
      events: "Events",
    }[key];
    const c = counts[key];
    btn.innerHTML = c !== undefined ? `${esc(baseText)}<span class="tab-count">${c}</span>` : esc(baseText);
  }
  return true;
}

/* Server fetches for active tab + commits */
function requireArrayField(data, field, label) {
  if (!Array.isArray(data[field])) {
    throw new Error(`Invalid ${label} response: expected ${field} to be an array`);
  }
}

function requireObjectRows(data, field, label) {
  requireArrayField(data, field, label);
  if (data[field].some((row) => !row || typeof row !== "object" || Array.isArray(row))) {
    throw new Error(`Invalid ${label} response: expected ${field} rows to be objects`);
  }
}

function validateActiveTabPayload(tab, data) {
  if (["queue", "ledger", "dispositions"].includes(tab)) {
    requireObjectRows(data, "items", tab);
  } else if (tab === "metrics") {
    requireObjectRows(data, "slices", tab);
  } else if (tab === "events") {
    requireObjectRows(data, "events", tab);
    requireArrayField(data, "kinds", tab);
  } else if (tab === "logs") {
    if (!data.active || typeof data.active !== "object" || Array.isArray(data.active)) {
      throw new Error("Invalid logs response: expected active to be an object");
    }
    requireArrayField(data.active, "lines", "logs active");
    requireObjectRows(data, "files", "logs");
  }
  return data;
}

async function fetchActiveTabData({ auto = false } = {}) {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const pid = encodeURIComponent(projectId);
  const tab = state.activeTab;
  const v = state.views[tab];
  if (!v) return;
  // Paused older-window log view must not shift on background polls.
  if (auto && tab === "logs" && v.offset > 0) return;

  let url = "";
  if (tab === "queue") {
    url = `/api/projects/${pid}/items?${new URLSearchParams({ bucket: "queue", page: v.page, page_size: v.pageSize, q: v.q })}`;
  } else if (tab === "ledger") {
    url = `/api/projects/${pid}/items?${new URLSearchParams({ bucket: "ledger", page: v.page, page_size: v.pageSize, kind: v.kind, q: v.q })}`;
  } else if (tab === "dispositions") {
    url = `/api/projects/${pid}/items?${new URLSearchParams({ bucket: "dispositions", page: v.page, page_size: v.pageSize, status: v.status, q: v.q })}`;
  } else if (tab === "logs") {
    url = `/api/projects/${pid}/logs?${new URLSearchParams({ source: v.source, file: v.file, lines: v.lines, offset: v.offset, q: v.q })}`;
  } else if (tab === "metrics") {
    url = `/api/projects/${pid}/coverage?${new URLSearchParams({ page: v.page, page_size: v.pageSize, q: v.q })}`;
  } else if (tab === "events") {
    url = `/api/projects/${pid}/events?${new URLSearchParams({ page: v.page, page_size: v.pageSize, kind: v.kind, q: v.q })}`;
  } else {
    return;
  }

  const seq = ++state.reqSeq.tab;
  try {
    const data = await apiFetch(url);
    if (seq !== state.reqSeq.tab || state.selectedId !== projectId || state.activeTab !== tab) return;
    validateActiveTabPayload(tab, data);
    v.data = data;
    v.error = null;
    if (typeof data.page === "number") v.page = data.page;
  } catch (err) {
    if (seq !== state.reqSeq.tab || state.selectedId !== projectId || state.activeTab !== tab) return;
    v.error = err.message || "Request failed";
    if (auto) throw err;
    v.data = null;
  }
}

async function fetchCommitsData({ auto = false } = {}) {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const pid = encodeURIComponent(projectId);
  const v = state.views.commits;
  const qs = new URLSearchParams({ page: v.page, page_size: v.pageSize, q: v.q });
  const seq = ++state.reqSeq.commits;
  try {
    const data = await apiFetch(`/api/projects/${pid}/commits?${qs}`);
    if (seq !== state.reqSeq.commits || state.selectedId !== projectId) return;
    requireObjectRows(data, "commits", "commits");
    v.data = data;
    v.error = null;
    if (typeof data.page === "number") v.page = data.page;
  } catch (err) {
    if (seq !== state.reqSeq.commits || state.selectedId !== projectId) return;
    v.error = err.message || "Request failed";
    if (auto) throw err;
    v.data = null;
  }
}

/* Mount tab toolbar ONCE per project+tab so inputs never lose focus on 3s polling */
function ensureTabShell(tab) {
  const key = `${state.selectedId}:${tab}`;
  if (state.renderedTabKey === key) return;
  state.renderedTabKey = key;
  state.renderSigs.tabBody = "";
  const host = $("tab-content");

  if (tab === "queue") {
    const v = state.views.queue;
    host.innerHTML = `
      <div class="tab-toolbar">
        <div class="toolbar-group">
          <label class="sr-only" for="queue-search">Search queue</label>
          <input type="search" id="queue-search" class="input input-sm toolbar-search" placeholder="Search queue..." value="${esc(v.q)}" autocomplete="off">
        </div>
        <span class="muted-meta" id="tab-hint">Open work items ordered by active priority.</span>
      </div>
      <div id="tab-list-body"></div>
      <div id="tab-pager" class="pager-bar"></div>
    `;
    const onSearch = debounce(async () => {
      const inp = $("queue-search");
      if (!inp) return;
      v.q = inp.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("queue-search").addEventListener("input", onSearch);
  } else if (tab === "ledger") {
    const v = state.views.ledger;
    host.innerHTML = `
      <div class="tab-toolbar">
        <div class="toolbar-group">
          <div class="segmented" role="group" aria-label="Filter completed items" id="ledger-kind-seg">
            <button type="button" class="seg-btn" data-lf="all" aria-pressed="${v.kind === "all"}">All</button>
            <button type="button" class="seg-btn" data-lf="problem" aria-pressed="${v.kind === "problem"}">Problems</button>
            <button type="button" class="seg-btn" data-lf="idea" aria-pressed="${v.kind === "idea"}">Ideas</button>
          </div>
          <label class="sr-only" for="ledger-search">Search done ledger</label>
          <input type="search" id="ledger-search" class="input input-sm toolbar-search" placeholder="Search title, area, SHA..." value="${esc(v.q)}" autocomplete="off">
        </div>
        <span class="muted-meta">Persistent ledger checked before filing new work.</span>
      </div>
      <div id="tab-list-body"></div>
      <div id="tab-pager" class="pager-bar"></div>
    `;
    for (const btn of $("ledger-kind-seg").querySelectorAll(".seg-btn")) {
      btn.addEventListener("click", async () => {
        v.kind = btn.dataset.lf;
        v.page = 1;
        for (const b of $("ledger-kind-seg").querySelectorAll(".seg-btn")) {
          b.setAttribute("aria-pressed", b.dataset.lf === v.kind ? "true" : "false");
        }
        await fetchActiveTabData();
        renderActiveTabData();
      });
    }
    const onSearch = debounce(async () => {
      const inp = $("ledger-search");
      if (!inp) return;
      v.q = inp.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("ledger-search").addEventListener("input", onSearch);
  } else if (tab === "dispositions") {
    const v = state.views.dispositions;
    host.innerHTML = `
      <div class="tab-toolbar">
        <div class="toolbar-group">
          <label class="sr-only" for="disp-status">Filter disposition status</label>
          <select id="disp-status" class="input select-inline">
            <option value="all" ${v.status === "all" ? "selected" : ""}>All statuses</option>
            <option value="blocked" ${v.status === "blocked" ? "selected" : ""}>Blocked</option>
            <option value="dismissed" ${v.status === "dismissed" ? "selected" : ""}>Dismissed</option>
            <option value="duplicate" ${v.status === "duplicate" ? "selected" : ""}>Duplicate</option>
            <option value="deferred" ${v.status === "deferred" ? "selected" : ""}>Deferred</option>
          </select>
          <label class="sr-only" for="disp-search">Search dispositions</label>
          <input type="search" id="disp-search" class="input input-sm toolbar-search" placeholder="Search reason, area, title..." value="${esc(v.q)}" autocomplete="off">
        </div>
      </div>
      <div id="tab-list-body"></div>
      <div id="tab-pager" class="pager-bar"></div>
    `;
    $("disp-status").addEventListener("change", async (ev) => {
      v.status = ev.target.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    const onSearch = debounce(async () => {
      const inp = $("disp-search");
      if (!inp) return;
      v.q = inp.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("disp-search").addEventListener("input", onSearch);
  } else if (tab === "logs") {
    const v = state.views.logs;
    host.innerHTML = `
      <div class="log-controls">
        <div class="toolbar-group">
          <div class="segmented" role="group" aria-label="Log stream" id="log-src-seg">
            <button type="button" class="seg-btn" data-ls="worker" aria-pressed="${v.source === "worker"}">Worker log</button>
            <button type="button" class="seg-btn" data-ls="controller" aria-pressed="${v.source === "controller"}">Controller log</button>
            <button type="button" class="seg-btn" data-ls="deploy" aria-pressed="${v.source === "deploy"}">Deploy log</button>
            <button type="button" class="seg-btn" data-ls="service" aria-pressed="${v.source === "service"}" id="log-svc-btn">Service log</button>
          </div>
          <label class="sr-only" for="log-file-select">Select phase log file</label>
          <select id="log-file-select" class="input select-inline log-file-select"></select>
        </div>
        <div class="toolbar-group">
          <label class="sr-only" for="log-depth">Log lines</label>
          <select id="log-depth" class="input select-inline" title="Lines per window">
            <option value="200" ${v.lines === 200 ? "selected" : ""}>200 lines</option>
            <option value="500" ${v.lines === 500 ? "selected" : ""}>500 lines</option>
            <option value="1000" ${v.lines === 1000 ? "selected" : ""}>1000 lines</option>
            <option value="2000" ${v.lines === 2000 ? "selected" : ""}>2000 lines</option>
          </select>
          <label class="sr-only" for="log-search">Filter log lines</label>
          <input type="search" id="log-search" class="input input-sm toolbar-search" placeholder="Filter entire log..." value="${esc(v.q)}" autocomplete="off">
          <label class="muted-meta">
            <input type="checkbox" id="chk-autoscroll" ${v.autoScroll ? "checked" : ""}> Auto-scroll
          </label>
        </div>
      </div>
      <div class="log-meta-row">
        <span class="mono" id="log-meta-text">Loading log...</span>
        <div class="toolbar-group">
          <button type="button" class="btn btn-ghost btn-sm" id="btn-log-older" hidden>Load older</button>
          <button type="button" class="btn btn-ghost btn-sm" id="btn-log-newer" hidden>Load newer</button>
          <button type="button" class="btn btn-secondary btn-sm" id="btn-log-latest" hidden>Jump to latest</button>
        </div>
      </div>
      <pre class="log-box" id="log-box"></pre>
    `;
    for (const btn of $("log-src-seg").querySelectorAll(".seg-btn")) {
      btn.addEventListener("click", async () => {
        v.source = btn.dataset.ls;
        v.offset = 0;
        for (const b of $("log-src-seg").querySelectorAll(".seg-btn")) {
          b.setAttribute("aria-pressed", b.dataset.ls === v.source ? "true" : "false");
        }
        await fetchActiveTabData();
        renderActiveTabData();
      });
    }
    $("log-file-select").addEventListener("change", async (ev) => {
      v.file = ev.target.value;
      v.offset = 0;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("log-depth").addEventListener("change", async (ev) => {
      v.lines = Number(ev.target.value) || 500;
      v.offset = 0;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    const onSearch = debounce(async () => {
      const inp = $("log-search");
      if (!inp) return;
      v.q = inp.value;
      v.offset = 0;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("log-search").addEventListener("input", onSearch);
    $("chk-autoscroll").addEventListener("change", (ev) => {
      v.autoScroll = ev.target.checked;
    });
    $("btn-log-older").addEventListener("click", async () => {
      v.offset += v.lines;
      v.autoScroll = false;
      $("chk-autoscroll").checked = false;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("btn-log-newer").addEventListener("click", async () => {
      v.offset = Math.max(0, v.offset - v.lines);
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("btn-log-latest").addEventListener("click", async () => {
      v.offset = 0;
      v.autoScroll = true;
      $("chk-autoscroll").checked = true;
      await fetchActiveTabData();
      renderActiveTabData();
    });
  } else if (tab === "metrics") {
    const v = state.views.metrics;
    host.innerHTML = `
      <h3 class="section-subhead">Phase performance</h3>
      <div class="data-table-wrap" id="metrics-phases-wrap"></div>
      <div class="tab-toolbar section-subhead-row">
        <h3 class="section-subhead">Discovery slice coverage</h3>
        <div class="toolbar-group">
          <label class="sr-only" for="coverage-search">Search discovery slices</label>
          <input type="search" id="coverage-search" class="input input-sm toolbar-search" placeholder="Search slice, mode, status..." value="${esc(v.q)}" autocomplete="off">
        </div>
      </div>
      <div class="data-table-wrap" id="tab-list-body"></div>
      <div id="tab-pager" class="pager-bar"></div>
      <h3 class="section-subhead">Hotspots</h3>
      <div id="metrics-hotspots-wrap"></div>
    `;
    const onSearch = debounce(async () => {
      const inp = $("coverage-search");
      if (!inp) return;
      v.q = inp.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("coverage-search").addEventListener("input", onSearch);
  } else if (tab === "events") {
    const v = state.views.events;
    host.innerHTML = `
      <div class="tab-toolbar">
        <div class="toolbar-group">
          <label class="sr-only" for="event-kind-select">Filter event kind</label>
          <select id="event-kind-select" class="input select-inline">
            <option value="all">All kinds</option>
          </select>
          <label class="sr-only" for="events-search">Search events</label>
          <input type="search" id="events-search" class="input input-sm toolbar-search" placeholder="Search events, item ID..." value="${esc(v.q)}" autocomplete="off">
        </div>
      </div>
      <div id="tab-list-body"></div>
      <div id="tab-pager" class="pager-bar"></div>
    `;
    $("event-kind-select").addEventListener("change", async (ev) => {
      v.kind = ev.target.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    const onSearch = debounce(async () => {
      const inp = $("events-search");
      if (!inp) return;
      v.q = inp.value;
      v.page = 1;
      await fetchActiveTabData();
      renderActiveTabData();
    });
    $("events-search").addEventListener("input", onSearch);
  }
}

function renderTabError(tab, message) {
  if (tab === "logs") {
    const metaEl = $("log-meta-text");
    if (metaEl) metaEl.textContent = `Could not load this tab: ${message}`;
    const box = $("log-box");
    if (box) box.textContent = "";
    return;
  }
  const host = $("tab-list-body") || $("tab-content");
  host.innerHTML = `
    <div class="state-inline">
      <p class="form-error">Could not load this tab: ${esc(message)}</p>
      <button type="button" class="btn btn-secondary btn-sm" id="btn-tab-retry">Retry</button>
    </div>
  `;
  const retry = $("btn-tab-retry");
  if (retry) {
    retry.addEventListener("click", async () => {
      state.views[tab].error = null;
      try {
        await fetchActiveTabData();
      } catch {
        // Error state is rendered from views[tab].error on the next render.
      }
      renderActiveTabData();
    });
  }
}

function renderActiveTabData() {
  const d = state.detail;
  if (!d) return;
  updateTabCounts(d);
  const tab = state.activeTab;
  ensureTabShell(tab);

  const tabView = state.views[tab];
  if (tabView && tabView.error && !tabView.data) {
    renderTabError(tab, tabView.error);
    return;
  }

  if (tab === "queue" || tab === "ledger" || tab === "dispositions") {
    const v = state.views[tab];
    const data = v.data;
    const body = $("tab-list-body");
    const pager = $("tab-pager");
    if (!data) {
      body.innerHTML = `<p class="empty-note">Loading...</p>`;
      pager.innerHTML = "";
      return;
    }
    if (tab === "ledger") {
      const seg = $("ledger-kind-seg");
      if (seg) {
        const allBtn = seg.querySelector('[data-lf="all"]');
        const probBtn = seg.querySelector('[data-lf="problem"]');
        const ideaBtn = seg.querySelector('[data-lf="idea"]');
        if (allBtn) allBtn.textContent = `All (${d.counts.problems_done + d.counts.ideas_done})`;
        if (probBtn) probBtn.textContent = `Problems (${d.counts.problems_done})`;
        if (ideaBtn) ideaBtn.textContent = `Ideas (${d.counts.ideas_done})`;
      }
    }
    const emptyCopy = {
      queue: ["Queue is empty.", v.q ? "No open items match your search." : "In watch mode the next discovery round finds up to 1 problem and 1 improvement."],
      ledger: ["No completed items.", v.q ? "No completed items match your filter." : "Verified fixes and implemented ideas appear here once checks and review pass."],
      dispositions: ["No blocked, dismissed, or deferred items.", v.q ? "No dispositions match your filter." : "Quarantined failures and historical dispositions appear here with their full reason."],
    }[tab];
    body.innerHTML = renderItemRows(data.items, emptyCopy[0], emptyCopy[1], data.server_now || d.server_now);
    for (const rowBtn of body.querySelectorAll(".item-row")) {
      rowBtn.addEventListener("click", () => openItemDrawer(rowBtn.dataset.itemLabel, rowBtn));
    }
    mountPager(pager, {
      page: data.page,
      totalPages: data.total_pages,
      total: data.total,
      pageSize: data.page_size,
      pageSizes: [25, 50, 100],
      onPage: async (p) => {
        v.page = p;
        await fetchActiveTabData();
        renderActiveTabData();
      },
      onPageSize: async (sz) => {
        v.pageSize = sz;
        v.page = 1;
        await fetchActiveTabData();
        renderActiveTabData();
      },
    });
  } else if (tab === "logs") {
    const v = state.views.logs;
    const data = v.data;
    const fileSel = $("log-file-select");
    const metaEl = $("log-meta-text");
    const olderBtn = $("btn-log-older");
    const newerBtn = $("btn-log-newer");
    const latestBtn = $("btn-log-latest");
    const box = $("log-box");

    const svcBtn = $("log-svc-btn");
    if (svcBtn) {
      const matched = Boolean(d.git && d.git.build_drift && d.git.build_drift.service);
      svcBtn.title = matched ? "Journal or container log for the matched live service" : "No service matched for this project in services.json";
    }

    fileSel.hidden = v.source !== "worker";
    if (!data) {
      metaEl.textContent = "Loading log...";
      box.textContent = "";
      return;
    }

    // Update historical phase log dropdown only when file list changes
    if (v.source === "worker") {
      const files = data.files || [];
      const sig = files.map((f) => f.name).join("|");
      if (fileSel.dataset.sig !== sig) {
        fileSel.dataset.sig = sig;
        fileSel.innerHTML = "";
        if (!files.length) {
          const opt = document.createElement("option");
          opt.value = "";
          opt.textContent = "No phase logs yet";
          fileSel.appendChild(opt);
        } else {
          files.forEach((f, idx) => {
            const opt = document.createElement("option");
            opt.value = f.name;
            opt.textContent = `${idx === 0 ? "Latest · " : ""}${formatFinnish(f.mtime_ms)} (${formatBytes(f.size_bytes)})`;
            fileSel.appendChild(opt);
          });
        }
      }
      const selectedName = v.file || (data.active && data.active.name) || "";
      if (selectedName && fileSel.value !== selectedName) {
        fileSel.value = selectedName;
      }
    }

    const active = data.active || { lines: [], total_lines: 0, matched_lines: 0, start_line: 0, end_line: 0, has_older: false, has_newer: false };
    const serviceMeta = data.service || null;
    if (v.source === "service" && serviceMeta && !serviceMeta.matched) {
      metaEl.textContent = serviceMeta.name
        ? `Service log unavailable: ${serviceMeta.name}`
        : "No service matched for this project in services.json.";
      olderBtn.hidden = true;
      newerBtn.hidden = v.offset <= 0;
      latestBtn.hidden = v.offset <= 0;
      box.textContent = serviceMeta.name ? `${serviceMeta.name}.` : "Set STEADYLOOP_SERVICES_JSON (or configure loop/deploy.json) with a matching service entry to stream live service logs here.";
      return;
    }
    const rangeTxt = active.lines.length
      ? `Lines ${active.start_line}–${active.end_line} of ${active.matched_lines}${v.q ? ` matching (${active.total_lines} total)` : ""}`
      : (v.q ? `0 matching lines (${active.total_lines} total)` : "0 lines");
    const nameTxt = active.name
      ? `${active.name}${active.mtime_ms ? ` · updated ${formatFinnish(active.mtime_ms)}` : ""}${active.size_bytes ? ` · ${formatBytes(active.size_bytes)}` : ""}`
      : "No log file yet";
    metaEl.textContent = `${nameTxt} · ${rangeTxt}`;

    olderBtn.hidden = !active.has_older;
    olderBtn.textContent = `Load older (+${v.lines})`;
    newerBtn.hidden = v.offset <= 0;
    newerBtn.textContent = `Load newer (-${Math.min(v.lines, v.offset)})`;
    latestBtn.hidden = v.offset <= 0;

    const prevScrollBottom = box.scrollHeight - box.scrollTop - box.clientHeight;
    box.textContent = active.lines.length ? active.lines.join("\n") : (v.q ? "No lines match your filter." : "No log lines recorded yet.");
    if (v.autoScroll && v.offset === 0) {
      box.scrollTop = box.scrollHeight;
    } else if (prevScrollBottom < 40 && v.offset === 0) {
      box.scrollTop = box.scrollHeight;
    }
  } else if (tab === "metrics") {
    const v = state.views.metrics;
    const m = d.metrics;
    const phaseRows = m.phases.length
      ? m.phases.map((p) => `
          <tr>
            <td class="mono">${esc(p.phase)}</td>
            <td class="mono">${p.runs}</td>
            <td class="mono">${p.ok_runs}/${p.runs}</td>
            <td class="mono">${formatDuration(p.avg_sec || 0)}</td>
            <td class="mono">${p.avg_tools ?? 0}</td>
            <td class="mono">${p.repaired}</td>
          </tr>
        `).join("")
      : `<tr><td colspan="6" class="empty-note">No completed phase metrics yet.</td></tr>`;
    $("metrics-phases-wrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Phase</th><th>Runs</th><th>Pass</th><th>Avg time</th><th>Avg tools</th><th>Repairs</th></tr></thead>
        <tbody>${phaseRows}</tbody>
      </table>
    `;

    const data = v.data;
    const slices = data ? data.slices : [];
    const sliceRows = slices.length
      ? slices.map((s) => `
          <tr>
            <td class="mono">${esc(s.slice)}</td>
            <td class="mono">${esc(s.mode)}</td>
            <td class="status-word ${s.status === "failed" ? "sw-blocked" : "sw-done"}">${esc(s.status)}</td>
            <td class="mono">${s.findings_count}</td>
            <td class="mono">${esc(s.head || "not recorded")}</td>
            <td title="${esc(formatRelative(s.stamp_ms, d.server_now))}">${esc(formatFinnish(s.stamp_ms))}</td>
            <td class="slice-summary">${esc(s.summary || "")}</td>
          </tr>
        `).join("")
      : `<tr><td colspan="7" class="empty-note">${data ? "No matching discovery slices." : "Loading..."}</td></tr>`;
    $("tab-list-body").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Slice</th><th>Mode</th><th>Status</th><th>Findings</th><th>Head</th><th>Audited</th><th>Summary</th></tr></thead>
        <tbody>${sliceRows}</tbody>
      </table>
    `;
    if (data) {
      mountPager($("tab-pager"), {
        page: data.page,
        totalPages: data.total_pages,
        total: data.total,
        pageSize: data.page_size,
        pageSizes: [25, 50, 100],
        onPage: async (p) => {
          v.page = p;
          await fetchActiveTabData();
          renderActiveTabData();
        },
        onPageSize: async (sz) => {
          v.pageSize = sz;
          v.page = 1;
          await fetchActiveTabData();
          renderActiveTabData();
        },
      });
    }

    $("metrics-hotspots-wrap").innerHTML = m.hotspots.length
      ? `<div class="now-telemetry">${m.hotspots.map((h) => `<span><strong class="mono">${esc(h.area)}</strong> (${h.done_count} fixes)</span>`).join("")}</div>`
      : `<p class="empty-note">No recurring hotspots yet.</p>`;
  } else if (tab === "events") {
    const v = state.views.events;
    const data = v.data;
    const body = $("tab-list-body");
    const pager = $("tab-pager");
    const kindSel = $("event-kind-select");

    if (!data) {
      body.innerHTML = `<p class="empty-note">Loading events...</p>`;
      pager.innerHTML = "";
      return;
    }

    const kindsSig = (data.kinds || []).join("|");
    if (kindSel.dataset.sig !== kindsSig) {
      kindSel.dataset.sig = kindsSig;
      kindSel.innerHTML = `<option value="all">All kinds</option>` + (data.kinds || []).map((k) => `<option value="${esc(k)}">${esc(k)}</option>`).join("");
      kindSel.value = v.kind;
    }

    if (!data.events.length) {
      body.innerHTML = `<p class="empty-note">${v.q || v.kind !== "all" ? "No events match your filter." : "No controller events recorded yet."}</p>`;
    } else {
      body.innerHTML = `<div class="event-list">${data.events.map((ev) => `
        <div class="event-row">
          <div class="event-head">
            <span><span class="event-kind">${esc(ev.kind)}</span>${ev.item_label ? ` · <button type="button" class="link-btn mono" data-ev-item="${esc(ev.item_label)}">${esc(ev.item_label)}</button>` : ""}</span>
            <span title="${esc(formatRelative(ev.stamp_ms, data.server_now))}">${esc(formatFinnish(ev.stamp_ms))}</span>
          </div>
          <div>${esc(ev.detail)}</div>
        </div>
      `).join("")}</div>`;
      for (const btn of body.querySelectorAll("[data-ev-item]")) {
        btn.addEventListener("click", () => openItemDrawer(btn.dataset.evItem, btn));
      }
    }

    mountPager(pager, {
      page: data.page,
      totalPages: data.total_pages,
      total: data.total,
      pageSize: data.page_size,
      pageSizes: [25, 50, 100],
      onPage: async (p) => {
        v.page = p;
        await fetchActiveTabData();
        renderActiveTabData();
      },
      onPageSize: async (sz) => {
        v.pageSize = sz;
        v.page = 1;
        await fetchActiveTabData();
        renderActiveTabData();
      },
    });
  }
}

function appendRestartServiceButtons(container) {
  if (!state.confirmServiceRestart) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-secondary btn-sm";
    btn.textContent = "Restart service";
    btn.disabled = state.busyAction;
    btn.title = "Restart the matched live service without rebuilding";
    btn.addEventListener("click", () => {
      state.confirmServiceRestart = true;
      if (state.detail) renderGitPanel(state.detail);
      if (state.drawerMode === "deploy" && state.deploy) renderDeployDrawer(state.deploy, { force: true });
    });
    container.appendChild(btn);
    return;
  }
  const confirmBtn = document.createElement("button");
  confirmBtn.type = "button";
  confirmBtn.className = "btn btn-danger btn-sm";
  confirmBtn.textContent = "Confirm restart service";
  confirmBtn.disabled = state.busyAction;
  confirmBtn.addEventListener("click", () => {
    state.confirmServiceRestart = false;
    sendServiceAction("restart");
  });
  container.appendChild(confirmBtn);

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "btn btn-ghost btn-sm";
  cancelBtn.textContent = "Cancel";
  cancelBtn.addEventListener("click", () => {
    state.confirmServiceRestart = false;
    if (state.detail) renderGitPanel(state.detail);
    if (state.drawerMode === "deploy" && state.deploy) renderDeployDrawer(state.deploy, { force: true });
  });
  container.appendChild(cancelBtn);
}

function renderGitPanel(d) {
  const g = d.git;
  const rt = d.runtime;
  const dep = d.deploy || {};
  const isRunning = ["running", "pausing", "paused", "resuming", "stopping", "restarting", "error"].includes(rt.run_state);

  $("git-mode-tag").textContent = g.workspace_mode === "isolated" ? "Isolated worktree" : "Shared checkout";

  const drift = g.build_drift || {};
  const svc = drift.service;
  const hasBuildDrift = typeof drift.commits_since_build === "number" && drift.commits_since_build > 0;
  const hasSvcDrift = typeof drift.commits_since_service_start === "number" && drift.commits_since_service_start > 0;
  const driftWarn = hasBuildDrift || hasSvcDrift || g.behind_origin > 0;

  let driftRows = "";
  if (g.workspace_mode === "isolated") {
    driftRows += `
      <div class="drift-row">
        <span>Worktree ahead of ${esc(g.target_branch)}</span>
        <strong class="mono">${g.ahead_of_origin} commit${g.ahead_of_origin === 1 ? "" : "s"}</strong>
      </div>
      <div class="drift-row">
        <span>${esc(g.target_branch)} ahead of worktree</span>
        <strong class="mono">${g.behind_origin} commit${g.behind_origin === 1 ? "" : "s"}</strong>
      </div>
    `;
  }
  if (drift.build_mtime_ms) {
    const cBuild = drift.commits_since_build ?? 0;
    driftRows += `
      <div class="drift-row">
        <span>${esc(g.target_branch)} vs dist build</span>
        <strong class="mono" title="Built ${esc(formatFinnish(drift.build_mtime_ms))}">${cBuild} commit${cBuild === 1 ? "" : "s"} newer</strong>
      </div>
    `;
  }
  if (svc) {
    const cSvc = drift.commits_since_service_start;
    const svcText = svc.active_state === "active"
      ? `active${cSvc > 0 ? ` (${cSvc} commit${cSvc === 1 ? "" : "s"} behind ${g.target_branch})` : " (current)"}`
      : svc.active_state;
    driftRows += `
      <div class="drift-row">
        <span>Live service (<span class="mono">${esc(svc.unit)}</span>)</span>
        <strong title="${svc.started_ms ? `Started ${esc(formatFinnish(svc.started_ms))}` : ""}">${esc(svcText)}</strong>
      </div>
    `;
  }

  $("git-summary").innerHTML = `
    <div class="kv-grid">
      <div class="kv-card">
        <div class="kv-k">Active branch</div>
        <div class="kv-v mono">${esc(g.branch || "detached")}</div>
        <div class="kv-sub mono">HEAD ${esc(g.head_short || "none")}</div>
      </div>
      <div class="kv-card">
        <div class="kv-k">${g.workspace_mode === "isolated" ? `Target (${esc(g.target_branch)})` : "Checkout path"}</div>
        <div class="kv-v mono">${g.workspace_mode === "isolated" ? esc(g.origin_head_short || "none") : esc(g.active_root)}</div>
        <div class="kv-sub mono">${g.workspace_mode === "isolated" ? esc(g.origin_root) : ""}</div>
      </div>
    </div>
    ${driftRows ? `<div class="drift-banner ${driftWarn ? "drift-warn" : ""}">${driftRows}</div>` : ""}
  `;

  // Deploy & worktree actions
  const wtHost = $("worktree-actions");
  wtHost.innerHTML = "";

  // Service / release card whenever deploy.json is configured OR a live service matches.
  if (dep.configured || svc) {
    const job = dep.active_job;
    const jobRunning = job && job.status === "running";
    const lastDep = dep.last_deploy;
    const cardCls = jobRunning
      ? "deploy-running"
      : (dep.configured && dep.can_ship_now && (dep.commits_to_ship > 0 || dep.needs_build_or_restart))
        ? "deploy-ready"
        : (lastDep && lastDep.status === "failed")
          ? "deploy-failed"
          : "";
    const badges = [];
    if (dep.configured) {
      if (dep.commits_to_ship > 0) {
        badges.push(`<span class="deploy-badge badge-ok">${dep.commits_to_ship} verified ready</span>`);
      }
      if (dep.migrations_count > 0) {
        badges.push(`<span class="deploy-badge badge-warn">${dep.migrations_count} migration${dep.migrations_count === 1 ? "" : "s"}${dep.will_backup ? " · auto DB backup" : ""}</span>`);
      }
    }
    if (svc) {
      badges.push(`<span class="deploy-badge ${svc.active_state === "active" ? "badge-ok" : "badge-bad"}">${esc(svc.unit)}: ${esc(svc.active_state)}</span>`);
    }

    const card = document.createElement("div");
    card.className = `deploy-summary-card ${cardCls}`;

    let btnLabel = "Release & deploy";
    let btnClass = "btn btn-secondary btn-sm";
    if (jobRunning) {
      btnLabel = "View live release...";
      btnClass = "btn btn-primary btn-sm";
    } else if (dep.configured && dep.commits_to_ship > 0 && dep.can_ship_now) {
      btnLabel = `Ship ${dep.commits_to_ship} commit${dep.commits_to_ship === 1 ? "" : "s"} to live`;
      btnClass = "btn btn-ok btn-sm";
    } else if (dep.configured && dep.needs_build_or_restart && dep.can_ship_now) {
      btnLabel = "Rebuild & restart live";
      btnClass = "btn btn-primary btn-sm";
    }

    let subText;
    if (!dep.configured) {
      subText = "No loop/deploy.json yet. Add one to enable build, SQLite backup on migrations, and health-verified releases. Direct service restarts work now.";
    } else if (jobRunning) {
      subText = job.message;
    } else if (lastDep) {
      subText = `Last release ${formatFinnish(lastDep.finished_ms || lastDep.started_ms)}: ${lastDep.status} (${String(lastDep.target_sha ?? "").slice(0, 10)})`;
    } else {
      subText = "Integrates verified commits, backs up DB on migrations, builds, restarts, and verifies health.";
    }

    const cardTitle = dep.configured ? (dep.name || "Live release") : (svc.title || svc.unit || "Live service");
    card.innerHTML = `
      <div class="deploy-card-head">
        <strong class="deploy-card-title">${esc(cardTitle)}</strong>
        <div class="toolbar-group">${badges.join("")}</div>
      </div>
      <p class="wt-hint">${esc(subText)}</p>
      <div class="wt-btn-row"></div>
    `;
    const actionRow = card.querySelector(".wt-btn-row");
    if (dep.configured) {
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = btnClass;
      openBtn.id = "btn-open-deploy";
      openBtn.textContent = btnLabel;
      openBtn.addEventListener("click", (ev) => openDeployDrawer(ev.currentTarget));
      actionRow.appendChild(openBtn);
    }
    if (svc) {
      appendRestartServiceButtons(actionRow);
    }
    wtHost.appendChild(card);
  }

  if (g.workspace_mode === "isolated") {
    const row = document.createElement("div");
    row.className = "wt-btn-row";

    if (g.behind_origin > 0 || (g.base && g.origin_head && g.base !== g.origin_head)) {
      const syncBtn = document.createElement("button");
      syncBtn.type = "button";
      syncBtn.className = "btn btn-secondary btn-sm";
      syncBtn.textContent = `Sync ${g.target_branch} into worktree`;
      syncBtn.disabled = isRunning || state.busyAction || g.dirty_files.length > 0;
      syncBtn.addEventListener("click", () => sendWorkspaceAction("sync"));
      row.appendChild(syncBtn);
    }

    if (state.confirmIntegrate && g.verified_ready && !isRunning) {
      const confirmInt = document.createElement("button");
      confirmInt.type = "button";
      confirmInt.className = "btn btn-primary btn-sm";
      confirmInt.textContent = `Confirm fast-forward ${g.target_branch}`;
      confirmInt.disabled = state.busyAction;
      confirmInt.addEventListener("click", () => {
        state.confirmIntegrate = false;
        sendWorkspaceAction("integrate", g.origin_head);
      });
      row.appendChild(confirmInt);

      const cancelInt = document.createElement("button");
      cancelInt.type = "button";
      cancelInt.className = "btn btn-ghost btn-sm";
      cancelInt.textContent = "Cancel";
      cancelInt.addEventListener("click", () => {
        state.confirmIntegrate = false;
        renderGitPanel(state.detail);
      });
      row.appendChild(cancelInt);
    } else if (g.ahead_of_origin > 0) {
      const intBtn = document.createElement("button");
      intBtn.type = "button";
      intBtn.className = "btn btn-secondary btn-sm";
      intBtn.textContent = `Integrate only (${g.ahead_of_origin} into ${g.target_branch})`;
      intBtn.disabled = isRunning || !g.verified_ready || state.busyAction;
      intBtn.addEventListener("click", () => {
        state.confirmIntegrate = true;
        renderGitPanel(state.detail);
      });
      row.appendChild(intBtn);
    }

    if (row.children.length) {
      wtHost.appendChild(row);
    }

    const blockingOrigin = g.origin_blocking_files || [];
    const benignOrigin = g.origin_benign_untracked || [];
    let hint = "";
    if (g.ahead_of_origin > 0) {
      if (isRunning) {
        hint = dep.configured
          ? `Controller is active. Use "Ship to live" for verified commits or stop the loop before integrating.`
          : `Stop the loop first before integrating verified worktree commits into ${g.target_branch}.`;
      } else if (g.behind_origin > 0) {
        hint = `${g.target_branch} moved ahead; sync and verify the combined tree before integrating.`;
      } else if (g.dirty_files.length > 0 || blockingOrigin.length > 0) {
        hint = "Worktree and tracked origin files must be clean before integration.";
      } else if (!g.verified_ready) {
        hint = "Worktree needs a current verified checks-and-review receipt before fast-forwarding.";
      } else {
        hint = `Verified receipt matches HEAD ${g.head_short}.${benignOrigin.length ? ` (${benignOrigin.length} unrelated untracked origin file(s) ignored safely.)` : ""}`;
      }
    } else {
      hint = `Worktree is even with ${g.target_branch}. Verified loop commits will accumulate here safely.`;
    }
    const p = document.createElement("p");
    p.className = "wt-hint";
    p.textContent = hint;
    wtHost.appendChild(p);
  } else if (g.branch && g.head) {
    // Shared checkout of a Git repo: offer isolated worktree creation while stopped.
    if (!isRunning) {
      const row = document.createElement("div");
      row.className = "wt-btn-row";
      if (state.confirmCreateWorktree) {
        const confirmBtn = document.createElement("button");
        confirmBtn.type = "button";
        confirmBtn.className = "btn btn-primary btn-sm";
        confirmBtn.textContent = "Confirm create isolated worktree";
        confirmBtn.disabled = state.busyAction;
        confirmBtn.addEventListener("click", () => {
          state.confirmCreateWorktree = false;
          sendWorkspaceAction("create");
        });
        row.appendChild(confirmBtn);

        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-ghost btn-sm";
        cancelBtn.textContent = "Cancel";
        cancelBtn.addEventListener("click", () => {
          state.confirmCreateWorktree = false;
          renderGitPanel(state.detail);
        });
        row.appendChild(cancelBtn);
      } else {
        const createBtn = document.createElement("button");
        createBtn.type = "button";
        createBtn.className = "btn btn-secondary btn-sm";
        createBtn.textContent = "Create isolated worktree";
        createBtn.disabled = state.busyAction;
        createBtn.title = "Create a separate Git worktree so loop builds never touch the live checkout";
        createBtn.addEventListener("click", () => {
          state.confirmCreateWorktree = true;
          renderGitPanel(state.detail);
        });
        row.appendChild(createBtn);
      }
      wtHost.appendChild(row);
    }
    const p = document.createElement("p");
    p.className = "wt-hint";
    p.textContent = isRunning
      ? "Stop the loop before creating an isolated worktree; a paused controller still holds its run locks."
      : "Isolated worktrees keep loop builds and checks out of the live checkout.";
    wtHost.appendChild(p);
  }

  // Git status
  const statusEl = $("git-status-block");
  const dirtyHtml = g.dirty_files.length
    ? `<ul class="dirty-list">${g.dirty_files.map((f) => `<li class="dirty-item"><span class="dirty-xy">${esc(f.xy)}</span><span>${esc(f.path)}</span></li>`).join("")}</ul>`
    : `<p class="empty-note">Clean working tree.</p>`;
  const originBlocking = g.origin_blocking_files || [];
  const originBenign = g.origin_benign_untracked || [];
  let originDirtyHtml = "";
  if (originBlocking.length || originBenign.length) {
    const scopeLabel = g.workspace_mode === "isolated" ? "Origin checkout" : "Checkout";
    const label = originBlocking.length
      ? `${scopeLabel} (${originBlocking.length} modified, ${originBenign.length} benign untracked)`
      : `${scopeLabel} (${originBenign.length} benign untracked${g.workspace_mode === "isolated" ? " · does not block deploy" : ""})`;
    const combined = [...originBlocking, ...originBenign];
    originDirtyHtml = `<p class="git-status-title git-status-sub">${esc(label)}</p><ul class="dirty-list">${combined.map((f) => `<li class="dirty-item"><span class="dirty-xy">${esc(f.xy)}</span><span>${esc(f.path)}</span></li>`).join("")}</ul>`;
  }

  statusEl.innerHTML = `
    <p class="git-status-title">Git status (${g.workspace_mode === "isolated" ? "worktree" : "checkout"})</p>
    ${dirtyHtml}
    ${originDirtyHtml}
  `;
}

function renderCommits() {
  const d = state.detail;
  const v = state.views.commits;
  const data = v.data;
  const list = $("commits-list");
  const pager = $("commits-pager");
  const meta = $("commits-meta");

  if (v.error && !data) {
    meta.textContent = "Commit fetch failed";
    pager.innerHTML = "";
    list.innerHTML = `
      <div class="state-inline">
        <p class="form-error">Could not load commits: ${esc(v.error)}</p>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-commits-retry">Retry</button>
      </div>
    `;
    $("btn-commits-retry").addEventListener("click", async () => {
      v.error = null;
      await fetchCommitsData();
      renderCommits();
    });
    return;
  }

  if (!data) {
    const fallback = d && d.git && Array.isArray(d.git.recent_commits)
      ? d.git.recent_commits.filter((cm) => cm && typeof cm === "object" && !Array.isArray(cm))
      : [];
    meta.textContent = d && d.git ? `${d.git.commits_total || fallback.length} total` : "";
    if (!fallback.length) {
      list.innerHTML = `<p class="empty-note">Loading commits...</p>`;
      return;
    }
    list.innerHTML = fallback.map((cm) => renderCommitButton(cm, d.server_now)).join("");
    wireCommitRows(list);
    return;
  }

  meta.textContent = `${data.total} total`;
  if (!data.commits.length) {
    list.innerHTML = `<p class="empty-note">${v.q ? "No commits match your filter." : "No Git commits found."}</p>`;
  } else {
    list.innerHTML = data.commits.map((cm) => renderCommitButton(cm, data.server_now)).join("");
    wireCommitRows(list);
  }

  mountPager(pager, {
    page: data.page,
    totalPages: data.total_pages,
    total: data.total,
    pageSize: data.page_size,
    compact: true,
    onPage: async (p) => {
      v.page = p;
      await fetchCommitsData();
      renderCommits();
    },
    onPageSize: () => {},
  });
}

function renderCommitButton(cm, nowMs) {
  return `
    <button type="button" class="commit-row" data-sha="${esc(cm.sha)}">
      <div class="commit-top">
        <span class="commit-sha">${esc(cm.short_sha)}</span>
        ${cm.unintegrated ? `<span class="commit-new-tag">Worktree (unintegrated)</span>` : `<span class="commit-date" title="${esc(formatRelative(cm.timestamp_ms, nowMs))}">${esc(formatFinnish(cm.timestamp_ms))}</span>`}
      </div>
      <div class="commit-subject">${esc(cm.subject)}</div>
      ${cm.unintegrated ? `<div class="commit-date" title="${esc(formatRelative(cm.timestamp_ms, nowMs))}">${esc(formatFinnish(cm.timestamp_ms))} · ${esc(cm.author)}</div>` : ""}
    </button>
  `;
}

function wireCommitRows(list) {
  for (const btn of list.querySelectorAll(".commit-row")) {
    btn.addEventListener("click", () => openCommitDrawer(btn.dataset.sha, btn));
  }
}

function renderConfigSummary(d) {
  const cfg = d.config || {};
  const roundText = cfg.discovery_round
    ? `${cfg.discovery_round.problems ?? 1} problem + ${cfg.discovery_round.ideas ?? 1} idea/QOL per round`
    : "Legacy lens rotation";
  const fastChecks = Array.isArray(cfg.fast_checks) ? cfg.fast_checks : [];
  const checks = Array.isArray(cfg.checks) ? cfg.checks : [];
  const checksText = [...fastChecks, ...checks].join(", ") || "None configured";
  const scopeValid = Array.isArray(cfg.scope);
  const scopeText = scopeValid ? (cfg.scope.join(", ") || "Not configured") : "Invalid config: scope must be an array";
  const configWarning = scopeValid ? "" : `<p class="form-error">Invalid config: scope must be an array.</p>`;
  const timeoutText = cfg.timeout_seconds != null
    ? `${cfg.timeout_seconds}s phase · ${cfg.inactivity_timeout_seconds ?? "?"}s inactivity`
    : "Unbounded (pre-3.0 copy)";
  const agentLines = ["discover", "assess", "implement", "verify"].map((phase) => {
    const a = (cfg.agents && cfg.agents[phase]) || {};
    const spec = [
      a.profile ? `@${a.profile}` : "",
      a.provider || "",
      a.model || a.driver || "default",
      a.reasoning ? `(${a.reasoning})` : "",
      a.max_turns ? `${a.max_turns}t` : "",
      a.timeout_seconds ? `${a.timeout_seconds}s` : "",
      a.inactivity_timeout_seconds ? `idle ${a.inactivity_timeout_seconds}s` : "",
    ].filter(Boolean).join(" ");
    return `<div class="config-row"><span class="config-k">${esc(phase)}</span><span class="config-v mono">${esc(spec)}</span></div>`;
  }).join("");
  const escAgent = cfg.escalation_agent;
  const escLine = escAgent
    ? `<div class="config-row"><span class="config-k">escalation</span><span class="config-v mono">${esc([
        escAgent.profile ? `@${escAgent.profile}` : "",
        escAgent.provider || "",
        escAgent.model || "",
        escAgent.reasoning ? `(${escAgent.reasoning})` : "",
        escAgent.max_turns ? `${escAgent.max_turns}t` : "",
      ].filter(Boolean).join(" "))}</span></div>`
    : "";

  $("config-summary").innerHTML = `
    ${configWarning}
    <div class="config-list">
      <div class="config-row"><span class="config-k">Discovery</span><span class="config-v">${esc(roundText)}</span></div>
      <div class="config-row"><span class="config-k">Scope</span><span class="config-v mono">${esc(scopeText)}</span></div>
      <div class="config-row"><span class="config-k">Checks</span><span class="config-v mono">${esc(checksText)}</span></div>
      <div class="config-row"><span class="config-k">Commit on pass</span><span class="config-v mono">${cfg.commit_on_pass ? "yes" : "no"}</span></div>
      <div class="config-row"><span class="config-k">Phase timeout</span><span class="config-v mono">${esc(timeoutText)}</span></div>
      <div class="config-row"><span class="config-k">Quarantine</span><span class="config-v mono">${esc(cfg.quarantine_policy)}</span></div>
      ${agentLines}
      ${escLine}
    </div>
    ${d.project.goal ? `<pre class="goal-preview">${esc(d.project.goal)}</pre>` : ""}
  `;
}

function renderAll() {
  const d = state.detail;
  if (!d) return;
  $("loading-view").hidden = true;
  $("empty-view").hidden = true;
  $("error-view").hidden = true;
  $("cockpit").hidden = false;

  renderBanners(d);
  renderLivePanel(d);
  renderActiveTabData();
  renderGitPanel(d);
  renderCommits();
  renderConfigSummary(d);
  updateTabOverflowCue();

  const buildMeta = document.querySelector('meta[name="build"]');
  const stamp = buildMeta ? buildMeta.content : "";
  $("footer-build").textContent = `SteadyLoop Cockpit · master v${state.masterVersion || d.project.master_version} · build ${stamp}`;
  $("footer-clock").textContent = `Synced ${formatFinnish(d.server_now)}`;
  $("sync-meta").textContent = `Synced ${formatFinnish(d.server_now)}`;
}

/* Drawers & Modals */
function openDrawer(mode, title, subtitle, bodyHtml, triggerEl) {
  const generation = ++state.drawerGeneration;
  state.drawerMode = mode;
  state.lastTriggerEl = triggerEl || document.activeElement;
  $("drawer-title").textContent = title;
  $("drawer-subtitle").textContent = subtitle || "";
  $("drawer-body").innerHTML = bodyHtml;
  $("drawer-backdrop").hidden = false;
  clearDrawerAlert();
  $("drawer-panel").focus();
  return generation;
}

function drawerRequestIsCurrent(generation, mode, projectId) {
  return generation === state.drawerGeneration
    && state.drawerMode === mode
    && state.selectedId === projectId
    && !$("drawer-backdrop").hidden;
}

function closeDrawer() {
  const wasOpen = !$("drawer-backdrop").hidden;
  state.drawerGeneration += 1;
  state.drawerMode = null;
  $("drawer-backdrop").hidden = true;
  clearDrawerAlert();
  if (!wasOpen) return;
  if (state.lastTriggerEl && typeof state.lastTriggerEl.focus === "function") {
    state.lastTriggerEl.focus();
  }
}

/* Ship-to-live Deploy Drawer */
async function openDeployDrawer(triggerEl) {
  if (!state.selectedId) return;
  state.deploySig = "";
  state.confirmServiceRestart = false;
  openDrawer("deploy", "Ship to live", "Checking release preflight...", `<p class="empty-note">Inspecting Git, verified receipts, migrations, and service health...</p>`, triggerEl);
  await refreshDeployDrawer(true);
}

function deploySignature(dep) {
  const copy = { ...dep };
  delete copy.server_now;
  return JSON.stringify(copy);
}

async function refreshDeployDrawer(force = false) {
  const projectId = state.selectedId;
  const generation = state.drawerGeneration;
  if (!drawerRequestIsCurrent(generation, "deploy", projectId)) return;
  try {
    const dep = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/deploy`);
    if (!drawerRequestIsCurrent(generation, "deploy", projectId)) return;
    state.deploy = dep;
    const sig = deploySignature(dep);
    const bodyEmpty = !$("drawer-body").children.length;
    if (!force && sig === state.deploySig && !bodyEmpty) {
      return;
    }
    state.deploySig = sig;
    renderDeployDrawer(dep);
  } catch (err) {
    if (!drawerRequestIsCurrent(generation, "deploy", projectId)) return;
    $("drawer-body").innerHTML = `<p class="form-error">${esc(err.message)}</p>`;
  }
}

function renderDeploySteps(steps, nowMs) {
  const validSteps = Array.isArray(steps)
    ? steps.filter((st) => st && typeof st === "object" && !Array.isArray(st))
    : [];
  if (!validSteps.length) return "";
  return `
    <div class="deploy-step-list">
      ${validSteps.map((st) => {
        const durSec = st.started_ms
          ? Math.max(0, ((st.finished_ms || nowMs || Date.now()) - st.started_ms) / 1000)
          : 0;
        const badgeCls = st.status === "ok" ? "badge-ok" : st.status === "failed" ? "badge-bad" : "badge-warn";
        return `
          <div class="deploy-step step-${esc(st.status)}">
            <div class="deploy-step-head">
              <span>${esc(st.name)}</span>
              <span class="toolbar-group">
                <span class="mono muted-meta">${esc(formatDuration(durSec))}</span>
                <span class="deploy-badge ${badgeCls}">${esc(st.status)}${st.exit_code !== null && st.exit_code !== undefined && st.status === "failed" ? ` (${st.exit_code})` : ""}</span>
              </span>
            </div>
            ${st.output ? `<pre class="deploy-step-out">${esc(st.output)}</pre>` : ""}
          </div>
        `;
      }).join("")}
    </div>
  `;
}

function renderDeployDrawer(dep) {
  const body = $("drawer-body");
  const openHistoryIds = new Set(
    [...body.querySelectorAll("details[data-history-id]")].filter((el) => el.open).map((el) => el.dataset.historyId),
  );
  const prevScroll = body.scrollTop;
  state.deploySig = deploySignature(dep);

  $("drawer-title").textContent = dep.name || "Ship to live";
  $("drawer-subtitle").textContent = dep.workspace_mode === "isolated"
    ? `${dep.target_branch} ${dep.origin_head_short} -> ${dep.target_short}`
    : `Shared checkout at ${dep.origin_head_short}`;

  const job = dep.active_job;
  const jobRunning = job && job.status === "running";
  const svc = state.detail && state.detail.git && state.detail.git.build_drift ? state.detail.git.build_drift.service : null;

  const statusBadges = [];
  if (dep.verified) {
    statusBadges.push(`<span class="deploy-badge badge-ok">Verified receipt ${esc(dep.target_short)}</span>`);
  } else if (dep.ahead_of_main > 0) {
    statusBadges.push(`<span class="deploy-badge badge-bad">Receipt not verified</span>`);
  }
  if (dep.migrations_detected.length) {
    statusBadges.push(`<span class="deploy-badge badge-warn">${dep.migrations_detected.length} migration${dep.migrations_detected.length === 1 ? "" : "s"} · ${dep.will_backup ? "auto DB backup" : "no backup configured"}</span>`);
  } else {
    statusBadges.push(`<span class="deploy-badge">No schema migrations</span>`);
  }
  if (dep.workspace_mode === "isolated") {
    if (dep.origin_blocking_files.length) {
      statusBadges.push(`<span class="deploy-badge badge-bad">${dep.origin_blocking_files.length} blocking origin file(s)</span>`);
    } else {
      statusBadges.push(`<span class="deploy-badge badge-ok">Origin clean for fast-forward</span>`);
    }
  } else if (dep.origin_blocking_files.length) {
    statusBadges.push(`<span class="deploy-badge badge-warn">${dep.origin_blocking_files.length} uncommitted checkout file(s)</span>`);
  } else {
    statusBadges.push(`<span class="deploy-badge badge-ok">Checkout clean</span>`);
  }
  if (svc) {
    statusBadges.push(`<span class="deploy-badge ${svc.active_state === "active" ? "badge-ok" : "badge-bad"}">${esc(svc.unit)}: ${esc(svc.active_state)}</span>`);
  }

  let sharedDirtyHtml = "";
  if (dep.workspace_mode === "shared" && dep.origin_blocking_files.length) {
    sharedDirtyHtml = `
      <div class="detail-section">
        <h3>Uncommitted checkout changes</h3>
        <p class="wt-hint">Shared mode rebuilds read the working tree as-is. These files are kept and do not block a rebuild.</p>
        <ul class="deploy-commit-list">
          ${dep.origin_blocking_files.map((f) => `<li class="deploy-commit-item"><span class="mono">${esc(f.xy || "M")}</span><span>${esc(f.path)}</span></li>`).join("")}
        </ul>
      </div>
    `;
  }

  let blockersHtml = "";
  if (dep.blockers.length) {
    blockersHtml = `
      <div class="detail-section">
        <h3>Release blockers</h3>
        ${dep.blockers.map((b) => `<p class="form-error">${esc(b)}</p>`).join("")}
      </div>
    `;
  }

  let actionsHtml = "";
  if (jobRunning) {
    actionsHtml = `
      <div class="detail-section">
        <h3>Active release (${esc(job.mode)})</h3>
        <div class="toolbar-group row-gap-sm">
          <span class="deploy-badge badge-warn">Running: ${esc(job.message)}</span>
          ${job.cancellable ? `<button type="button" class="btn btn-danger-outline btn-sm" id="btn-deploy-cancel"${state.busyDeploy ? " disabled" : ""}>Cancel before release</button>` : ""}
        </div>
        ${renderDeploySteps(job.steps, dep.server_now)}
      </div>
    `;
  } else {
    const btns = [];
    const busyAttr = state.busyDeploy ? " disabled" : "";
    if (dep.can_ship_now) {
      if (dep.ship_modes.includes("integrate_and_deploy")) {
        btns.push(`<button type="button" class="btn btn-ok" data-deploy-mode="integrate_and_deploy"${busyAttr}>Ship ${dep.commits_to_ship} commit${dep.commits_to_ship === 1 ? "" : "s"} to live</button>`);
      }
      if (dep.ship_modes.includes("verified_now")) {
        btns.push(`<button type="button" class="btn btn-ok" data-deploy-mode="verified_now"${busyAttr}>Ship verified ${esc(dep.target_short)} now (keep loop running)</button>`);
      }
      if (dep.ship_modes.includes("stop_and_ship")) {
        btns.push(`<button type="button" class="btn btn-secondary" data-deploy-mode="stop_and_ship"${busyAttr}>Stop loop &amp; ship</button>`);
      }
      if (dep.ship_modes.includes("rebuild_and_restart")) {
        btns.push(`<button type="button" class="btn btn-primary" data-deploy-mode="rebuild_and_restart"${busyAttr}>Rebuild &amp; restart live service</button>`);
      }
    }
    actionsHtml = `
      <div class="detail-section">
        <h3>Actions</h3>
        <div class="wt-btn-row">${btns.length ? btns.join("") : `<span class="muted-meta">Nothing ready to ship right now.</span>`}</div>
        ${svc ? `<div class="wt-btn-row row-top-xs" id="deploy-svc-row"></div>` : ""}
        ${dep.origin_benign_untracked.length ? `<p class="wt-hint row-top-xs">${dep.origin_benign_untracked.length} unrelated untracked file(s) in origin will be left untouched.</p>` : ""}
      </div>
    `;
    if (job && job.status !== "running") {
      const badgeCls = job.status === "succeeded" ? "badge-ok" : "badge-bad";
      actionsHtml += `
        <div class="detail-section">
          <h3>Latest release run</h3>
          <div class="toolbar-group row-gap-xs">
            <span class="deploy-badge ${badgeCls}">${esc(job.status)}</span>
            <span class="muted-meta">${esc(job.message)}</span>
          </div>
          ${job.backup_path ? `<p class="wt-hint mono row-gap-xs">DB backup: ${esc(job.backup_path)}</p>` : ""}
          ${renderDeploySteps(job.steps, dep.server_now)}
        </div>
      `;
    }
  }

  let migrationsHtml = "";
  if (dep.migrations_detected.length) {
    migrationsHtml = `
      <div class="detail-section">
        <h3>Schema migrations in this release</h3>
        <ul class="deploy-commit-list">
          ${dep.migrations_detected.map((m) => `<li class="deploy-commit-item mono">${esc(m)}</li>`).join("")}
        </ul>
      </div>
    `;
  }

  let commitsHtml = "";
  if (dep.ship_commits && dep.ship_commits.length) {
    commitsHtml = `
      <div class="detail-section">
        <h3>Commits to ship (${dep.commits_to_ship})</h3>
        <ul class="deploy-commit-list">
          ${dep.ship_commits.map((c) => `
            <li class="deploy-commit-item">
              <span class="mono deploy-commit-sha">${esc(c.short_sha)}</span>
              <span>${esc(c.subject)}</span>
            </li>
          `).join("")}
        </ul>
      </div>
    `;
  }

  let historyHtml = "";
  const history = Array.isArray(dep.history)
    ? dep.history.filter((h) => h && typeof h === "object" && !Array.isArray(h))
    : [];
  if (history.length) {
    historyHtml = `
      <div class="detail-section">
        <h3>Release history (${history.length})</h3>
        <div class="deploy-step-list">
          ${history.map((h, idx) => {
            const bCls = h.status === "succeeded" ? "badge-ok" : h.status === "aborted" ? "badge-warn" : "badge-bad";
            const fromSha = String(h.from_sha ?? "");
            const targetSha = String(h.target_sha ?? "");
            const shaSpan = fromSha && targetSha && fromSha !== targetSha
              ? `${fromSha.slice(0, 8)} -> ${targetSha.slice(0, 8)}`
              : targetSha.slice(0, 8);
            const historyId = String(h.id || h.started_ms || idx);
            return `
              <details class="deploy-history-item" data-history-id="${esc(historyId)}">
                <summary>
                  <span>${esc(formatFinnish(h.finished_ms || h.started_ms))} · <span class="mono">${esc(shaSpan)}</span> (${esc(h.commits_to_ship || 0)} commits)</span>
                  <span class="deploy-badge ${bCls}">${esc(h.status)}</span>
                </summary>
                <p class="wt-hint history-note">${esc(h.message || "")}${h.backup_path ? ` · Backup: ${esc(h.backup_path)}` : ""}</p>
                ${renderDeploySteps(h.steps, h.finished_ms)}
              </details>
            `;
          }).join("")}
        </div>
      </div>
    `;
  }

  body.innerHTML = `
    <div class="toolbar-group">${statusBadges.join("")}</div>
    ${sharedDirtyHtml}
    ${blockersHtml}
    ${actionsHtml}
    ${migrationsHtml}
    ${commitsHtml}
    ${historyHtml}
  `;

  for (const details of body.querySelectorAll("details[data-history-id]")) {
    if (openHistoryIds.has(details.dataset.historyId)) {
      details.open = true;
    }
  }
  body.scrollTop = prevScroll;

  for (const btn of body.querySelectorAll("[data-deploy-mode]")) {
    btn.addEventListener("click", () => sendDeployAction("ship", btn.dataset.deployMode));
  }
  const cancelBtn = $("btn-deploy-cancel");
  if (cancelBtn) {
    cancelBtn.addEventListener("click", () => sendDeployAction("cancel"));
  }
  const svcRow = $("deploy-svc-row");
  if (svcRow) {
    appendRestartServiceButtons(svcRow);
  }
}

async function sendDeployAction(action, mode = "auto") {
  if (!state.selectedId || state.busyDeploy) return;
  const scope = captureMutationScope();
  state.busyDeploy = true;
  if (state.deploy) renderDeployDrawer(state.deploy);
  try {
    const res = await apiFetch(`/api/projects/${encodeURIComponent(scope.projectId)}/deploy`, {
      method: "POST",
      body: JSON.stringify({ action, mode }),
    });
    if (!scope.projectCurrent()) return;
    if (scope.drawerCurrent()) clearDrawerAlert();
    showAlert("ok", res.message || (action === "ship" ? "Release pipeline started." : "Cancel requested."));
    const refreshes = [refreshAll()];
    if (scope.drawerCurrent()) refreshes.push(refreshDeployDrawer(true));
    await Promise.all(refreshes);
  } catch (err) {
    reportMutationError(scope, err.message);
    if (scope.drawerCurrent()) await refreshDeployDrawer(true);
  } finally {
    state.busyDeploy = false;
    if (state.drawerMode === "deploy" && state.deploy) renderDeployDrawer(state.deploy);
  }
}

async function sendServiceAction(action) {
  if (!state.selectedId || state.busyAction) return;
  const scope = captureMutationScope();
  state.busyAction = true;
  if (state.detail) renderGitPanel(state.detail);
  if (state.drawerMode === "deploy" && state.deploy) renderDeployDrawer(state.deploy);
  try {
    const res = await apiFetch(`/api/projects/${encodeURIComponent(scope.projectId)}/service`, {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    if (!scope.projectCurrent()) return;
    if (scope.drawerCurrent()) clearDrawerAlert();
    showAlert("ok", res.message || `Service ${action} succeeded.`);
    await refreshAll();
    if (scope.drawerCurrent() && scope.mode === "deploy") await refreshDeployDrawer(true);
  } catch (err) {
    reportMutationError(scope, err.message);
  } finally {
    state.busyAction = false;
    if (state.detail) renderGitPanel(state.detail);
    if (state.drawerMode === "deploy" && state.deploy) renderDeployDrawer(state.deploy);
  }
}

async function sendUpgrade() {
  if (!state.selectedId || state.busyAction) return;
  state.busyAction = true;
  if (state.detail) renderControls(state.detail);
  try {
    const res = await apiFetch(`/api/projects/${encodeURIComponent(state.selectedId)}/upgrade`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    showAlert("ok", `Upgraded to v${res.version}${res.backup_path ? " with a SQLite backup" : ""}.`);
    await refreshAll();
  } catch (err) {
    showAlert("error", err.message);
  } finally {
    state.busyAction = false;
    if (state.detail) renderLivePanel(state.detail);
  }
}

async function openItemDrawer(label, triggerEl) {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const generation = openDrawer("item", label, "Loading item details...", `<p class="empty-note">Reading item from SQLite...</p>`, triggerEl);
  try {
    const it = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/items/${encodeURIComponent(label)}`);
    if (!drawerRequestIsCurrent(generation, "item", projectId)) return;
    const isActive = state.detail && state.detail.runtime.active_item && state.detail.runtime.active_item.label === it.label;
    const canReopen = !isActive && ["done", "dismissed", "duplicate", "deferred", "blocked"].includes(it.status);
    const canDispose = !isActive && !["done", "dismissed", "duplicate", "working", "verifying"].includes(it.status);

    let actionsHtml = "";
    if (canReopen || canDispose) {
      actionsHtml = `
        <div class="detail-section">
          <h3>Queue actions</h3>
          <div class="halt-form detail-actions">
            ${canDispose ? `<label class="sr-only" for="drawer-reason">Reason for deferring or dismissing</label><input type="text" id="drawer-reason" class="input" placeholder="Concrete reason for deferring or dismissing">` : ""}
            <div class="halt-buttons">
              ${canReopen ? `<button type="button" class="btn btn-primary btn-sm" id="btn-item-reopen">Reopen</button>` : ""}
              ${canDispose ? `<button type="button" class="btn btn-secondary btn-sm" id="btn-item-defer">Defer</button>` : ""}
              ${canDispose ? `<button type="button" class="btn btn-danger-outline btn-sm" id="btn-item-dismiss">Dismiss</button>` : ""}
            </div>
          </div>
        </div>
      `;
    }

    const bodyHtml = `
      <div class="detail-section">
        <h3>Title</h3>
        <p class="detail-text">${esc(it.title)}</p>
      </div>
      <div class="kv-grid">
        <div class="kv-card"><div class="kv-k">Status</div><div class="kv-v">${esc(it.status)}</div></div>
        <div class="kv-card"><div class="kv-k">Area</div><div class="kv-v mono">${esc(it.area)}</div></div>
        <div class="kv-card"><div class="kv-k">Priority / Impact / Effort</div><div class="kv-v mono">${esc(it.priority)} / ${esc(it.impact)} / ${esc(it.effort)}</div></div>
        <div class="kv-card"><div class="kv-k">Updated</div><div class="kv-v">${esc(formatFinnish(it.updated_ms))}</div></div>
        <div class="kv-card"><div class="kv-k">Created</div><div class="kv-v">${esc(formatFinnish(it.created_ms))}</div></div>
        <div class="kv-card"><div class="kv-k">Attempts / Stalls</div><div class="kv-v mono">${esc(it.attempts ?? 0)} / ${esc(it.stalls ?? 0)}</div></div>
        <div class="kv-card"><div class="kv-k">Blocker kind</div><div class="kv-v mono">${esc(it.blocker_kind || "none")}</div></div>
        <div class="kv-card"><div class="kv-k">Revision</div><div class="kv-v mono">${it.revision ? `<button type="button" class="link-btn mono" id="btn-item-revision">${esc(it.revision)}</button>` : "none"}</div></div>
      </div>
      <div class="detail-section"><h3>Evidence</h3><p class="detail-text">${esc(it.evidence || "None recorded.")}</p></div>
      <div class="detail-section"><h3>Acceptance criteria</h3><p class="detail-text">${esc(it.acceptance || "None recorded.")}</p></div>
      ${it.summary ? `<div class="detail-section"><h3>Summary</h3><p class="detail-text">${esc(it.summary)}</p></div>` : ""}
      ${it.last_failure ? `<div class="detail-section"><h3>Last failure</h3><p class="detail-text">${esc(it.last_failure)}</p></div>` : ""}
      ${it.disposition_reason ? `<div class="detail-section"><h3>Disposition reason</h3><p class="detail-text">${esc(it.disposition_reason)}</p></div>` : ""}
      ${it.quarantine_patch ? `<div class="detail-section"><h3>Quarantined diff patch</h3>${renderColoredDiff(it.quarantine_patch)}</div>` : ""}
      ${actionsHtml}
    `;
    $("drawer-title").textContent = `${it.label} (${it.kind})`;
    $("drawer-subtitle").textContent = `key: ${it.key}`;
    $("drawer-body").innerHTML = bodyHtml;

    const reasonInput = $("drawer-reason");
    if (reasonInput) {
      reasonInput.addEventListener("input", () => clearDrawerAlert());
    }
    const revisionBtn = $("btn-item-revision");
    if (revisionBtn && it.revision) {
      revisionBtn.addEventListener("click", () => openCommitDrawer(it.revision, revisionBtn));
    }
    const reopenBtn = $("btn-item-reopen");
    if (reopenBtn) {
      reopenBtn.addEventListener("click", () => sendItemAction(it.label, "reopen"));
    }
    const deferBtn = $("btn-item-defer");
    if (deferBtn) {
      deferBtn.addEventListener("click", () => sendItemAction(it.label, "defer", $("drawer-reason").value));
    }
    const dismissBtn = $("btn-item-dismiss");
    if (dismissBtn) {
      dismissBtn.addEventListener("click", () => sendItemAction(it.label, "dismiss", $("drawer-reason").value));
    }
  } catch (err) {
    if (!drawerRequestIsCurrent(generation, "item", projectId)) return;
    $("drawer-body").innerHTML = `<p class="form-error">${esc(err.message)}</p>`;
  }
}

function renderColoredDiff(diffText) {
  const lines = String(diffText || "").split("\n").map((line) => {
    const safe = esc(line);
    if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-add">${safe}</span>`;
    if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-del">${safe}</span>`;
    if (line.startsWith("@@")) return `<span class="diff-hunk">${safe}</span>`;
    return safe;
  });
  return `<pre class="diff-pre">${lines.join("\n")}</pre>`;
}

async function openCommitDrawer(sha, triggerEl) {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const commitSha = String(sha ?? "");
  const generation = openDrawer("commit", `Commit ${commitSha.slice(0, 10)}`, "Loading diff...", `<p class="empty-note">Running git show...</p>`, triggerEl);
  try {
    const cm = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/commits/${encodeURIComponent(commitSha)}`);
    if (!drawerRequestIsCurrent(generation, "commit", projectId)) return;
    $("drawer-title").textContent = `${cm.short_sha}: ${cm.subject}`;
    $("drawer-subtitle").textContent = `${cm.author} · ${formatFinnish(cm.timestamp_ms)}`;
    $("drawer-body").innerHTML = `
      ${cm.body ? `<div class="detail-section"><h3>Commit message</h3><p class="detail-text">${esc(cm.body)}</p></div>` : ""}
      <div class="detail-section">
        <h3>Patch ${cm.truncated ? "(truncated at 120 KiB)" : ""}</h3>
        ${renderColoredDiff(cm.diff)}
      </div>
    `;
  } catch (err) {
    if (!drawerRequestIsCurrent(generation, "commit", projectId)) return;
    $("drawer-body").innerHTML = `<p class="form-error">${esc(err.message)}</p>`;
  }
}

function openAddModal(triggerEl) {
  state.lastTriggerEl = triggerEl || document.activeElement;
  $("add-item-form").reset();
  $("add-form-error").hidden = true;
  if (state.detail && Array.isArray(state.detail.config.scope) && state.detail.config.scope.length) {
    $("add-area").placeholder = `${state.detail.config.scope[0]}/...`;
  }
  $("add-modal-backdrop").hidden = false;
  const firstInput = $("add-modal-panel").querySelector(".modal-body input, .modal-body select, .modal-body textarea");
  if (firstInput) firstInput.focus();
}

function closeAddModal() {
  if ($("add-modal-backdrop").hidden) return;
  $("add-modal-backdrop").hidden = true;
  if (state.lastTriggerEl && typeof state.lastTriggerEl.focus === "function") {
    state.lastTriggerEl.focus();
  }
}

/* Install repo modal */
function deployRestartCommand(st) {
  const s = st || {};
  if (s.type === "systemd-user" && s.unit) return ["systemctl", "--user", "restart", s.unit];
  if (s.type === "systemd-system" && s.unit) return ["sudo", "-n", "systemctl", "restart", s.unit];
  if (s.type === "docker" && s.container) return ["docker", "restart", s.container];
  return [];
}

function addInstallCheckRow(name = "", commandText = "") {
  const wrap = document.createElement("div");
  wrap.className = "check-row";
  wrap.innerHTML = `
    <input type="text" class="input input-sm check-name" placeholder="check name" aria-label="Check name" value="${esc(name)}">
    <input type="text" class="input input-sm check-cmd mono" placeholder="npm run test" aria-label="Check command" value="${esc(commandText)}">
    <button type="button" class="btn btn-ghost btn-sm btn-remove-check" aria-label="Remove check">Remove</button>
  `;
  wrap.querySelector(".btn-remove-check").addEventListener("click", () => wrap.remove());
  $("install-checks").appendChild(wrap);
}

function openInstallModal(triggerEl) {
  state.lastTriggerEl = triggerEl || document.activeElement;
  $("install-form").reset();
  $("install-form-error").hidden = true;
  $("install-directory").value = "loop";
  $("install-checks").innerHTML = "";
  $("install-repo-note").textContent = "";
  $("install-service-block").hidden = true;
  $("install-modal-backdrop").hidden = false;
  const firstField = $("install-modal-panel").querySelector(".modal-body select, .modal-body input, .modal-body textarea");
  if (firstField) firstField.focus();
  loadInstallRepos();
}

function closeInstallModal() {
  if ($("install-modal-backdrop").hidden) return;
  $("install-modal-backdrop").hidden = true;
  if (state.lastTriggerEl && typeof state.lastTriggerEl.focus === "function") {
    state.lastTriggerEl.focus();
  }
}

async function loadInstallRepos() {
  const sel = $("install-repo-select");
  sel.innerHTML = `<option value="">Loading repos...</option>`;
  try {
    const data = await apiFetch("/api/install/repos");
    state.installData = data;
    const repos = data.repos || [];
    sel.innerHTML = `<option value="">Select a repo...</option>` + repos.map((r, idx) =>
      `<option value="${idx}">${esc(r.name)}${r.is_git ? ` (${esc(r.branch || "git")})` : ""}${r.matched_service ? " · live service" : ""}</option>`,
    ).join("");
    const profSel = $("install-profile");
    profSel.innerHTML = (data.profiles || []).map((p) =>
      `<option value="${esc(p.name)}">${esc(p.name)}${p.model ? ` (${esc(p.provider || "")}/${esc(p.model)})` : ""}</option>`,
    ).join("");
    if (!repos.length) {
      $("install-repo-note").textContent = "No uninstalled repositories found. Enter a custom path inside ~ to install.";
    }
  } catch (err) {
    sel.innerHTML = `<option value="">Failed to load repos</option>`;
    $("install-repo-note").textContent = `Could not load repos: ${err.message}`;
  }
}

function applySelectedInstallRepo(idx) {
  const data = state.installData || { repos: [] };
  const repo = idx !== "" && data.repos ? data.repos[Number(idx)] : null;
  const block = $("install-service-block");
  if (!repo) {
    $("install-repo-note").textContent = "";
    block.hidden = true;
    $("install-deploy-toggle").checked = false;
    return;
  }
  $("install-project-path").value = repo.path;
  $("install-scope").value = (repo.suggested_scope || []).join(", ");
  $("install-checks").innerHTML = "";
  for (const check of repo.suggested_checks || []) {
    addInstallCheckRow(check.name, (check.command || []).join(" "));
  }
  if (!(repo.suggested_checks || []).length) {
    addInstallCheckRow("test", "");
  }
  $("install-isolated").checked = Boolean(repo.is_git && repo.matched_service);
  $("install-exclude").checked = Boolean(repo.is_git);
  const svc = repo.matched_service;
  if (svc) {
    const st = svc.status || {};
    const restart = deployRestartCommand(st);
    block.hidden = !restart.length;
    $("install-deploy-toggle").checked = Boolean(restart.length);
    block.dataset.restart = JSON.stringify(restart);
    block.dataset.title = svc.title || svc.id || "service";
    const healthUrl = svc.health && svc.health.url ? svc.health.url : "";
    block.dataset.health = healthUrl;
    $("install-service-detail").textContent = `Detected ${svc.title || svc.id} (${st.type || "service"} ${st.unit || st.container || ""}). Restart: ${restart.join(" ")}${healthUrl ? ` · Health ${healthUrl}` : ""}`;
  } else {
    block.hidden = true;
    $("install-deploy-toggle").checked = false;
  }
  $("install-repo-note").textContent = `${repo.path} · ${repo.is_git ? `git branch ${repo.branch || "detached"}` : "not a git repo"}`;
}

/* Reconcile external HEAD drawer */
function renderReconcileDrawer(res, reason) {
  const preview = res && res.preview ? res.preview : null;
  const projectId = state.selectedId;
  const generation = state.drawerGeneration;
  const body = $("drawer-body");
  if (!preview) {
    body.innerHTML = `<pre class="log-box">${esc((res && res.output) || "No preview returned.")}</pre>`;
    return;
  }
  const changed = preview.changed_since_baseline || [];
  const changedRows = Array.isArray(changed) && changed.length
    ? `<ul class="deploy-commit-list">${changed.map((c) => {
        const text = typeof c === "string" ? c : (c.path || c.file || JSON.stringify(c));
        const xy = typeof c === "object" && c ? (c.xy || c.status || "") : "";
        return `<li class="deploy-commit-item"><span class="mono">${esc(xy || "•")}</span><span>${esc(text)}</span></li>`;
      }).join("")}</ul>`
    : `<p class="empty-note">No source changes since the baseline.</p>`;
  body.innerHTML = `
    <div class="detail-section">
      <h3>Item</h3>
      <p class="detail-text mono">${esc(preview.item || "")}</p>
    </div>
    <div class="detail-section">
      <h3>Head</h3>
      <p class="detail-text mono">${esc(String(preview.previous_head ?? "").slice(0, 10))} -> ${esc(String(preview.head ?? "").slice(0, 10))}</p>
    </div>
    <div class="detail-section">
      <h3>Changed since baseline (${Array.isArray(changed) ? changed.length : 0})</h3>
      ${changedRows}
    </div>
    <div class="detail-section">
      <h3>Recovered findings</h3>
      <p class="detail-text">${esc(preview.recovered_findings ?? 0)}</p>
    </div>
    <div class="detail-section">
      <h3>Operator reason</h3>
      <p class="detail-text">${esc(preview.reason || reason)}</p>
    </div>
    <div class="wt-btn-row">
      <button type="button" class="btn btn-primary" id="btn-apply-reconcile"${preview.head ? "" : " disabled"}>Apply reconcile</button>
      <button type="button" class="btn btn-ghost" id="btn-cancel-reconcile">Cancel</button>
    </div>
  `;
  const applyBtn = $("btn-apply-reconcile");
  if (applyBtn) {
    applyBtn.addEventListener("click", async () => {
      if (!drawerRequestIsCurrent(generation, "reconcile", projectId)) return;
      applyBtn.disabled = true;
      applyBtn.textContent = "Applying...";
      try {
        await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/control`, {
          method: "POST",
          body: JSON.stringify({ action: "reconcile_apply", reason, expect_head: preview.head }),
        });
        if (!drawerRequestIsCurrent(generation, "reconcile", projectId)) return;
        closeDrawer();
        showAlert("ok", "Reconciliation applied. Item returns to checks under a fresh baseline.");
        await refreshAll();
      } catch (err) {
        if (!drawerRequestIsCurrent(generation, "reconcile", projectId)) return;
        setDrawerAlert(err.message);
        applyBtn.disabled = false;
        applyBtn.textContent = "Apply reconcile";
      }
    });
  }
  const cancelBtn = $("btn-cancel-reconcile");
  if (cancelBtn) {
    cancelBtn.addEventListener("click", closeDrawer);
  }
}

async function openReconcilePreview(triggerEl) {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const reason = ($("halt-reason").value || "").trim() || "Reviewed external HEAD change in Cockpit";
  const generation = openDrawer("reconcile", "Reconcile external HEAD", projectId, `<p class="empty-note">Previewing reconciliation...</p>`, triggerEl);
  try {
    const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/control`, {
      method: "POST",
      body: JSON.stringify({ action: "reconcile_preview", reason }),
    });
    if (!drawerRequestIsCurrent(generation, "reconcile", projectId)) return;
    state.reconcilePreview = res;
    renderReconcileDrawer(res, reason);
  } catch (err) {
    if (!drawerRequestIsCurrent(generation, "reconcile", projectId)) return;
    setDrawerAlert(err.message);
  }
}

async function runDoctor(triggerEl) {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const generation = openDrawer("doctor", "Doctor", projectId, `<p class="empty-note">Running run.py doctor...</p>`, triggerEl);
  try {
    const res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/doctor`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    if (!drawerRequestIsCurrent(generation, "doctor", projectId)) return;
    $("drawer-body").innerHTML = `<pre class="log-box">${esc(res.output || "No output.")}</pre>`;
  } catch (err) {
    if (!drawerRequestIsCurrent(generation, "doctor", projectId)) return;
    $("drawer-body").innerHTML = `<pre class="log-box">${esc(err.message)}</pre>`;
  }
}

/* Mutating API calls */
async function sendControl(action, extra = {}) {
  if (!state.selectedId || state.busyAction) return;
  const scope = captureMutationScope();
  const runId = state.detail && state.detail.runtime ? state.detail.runtime.run_id : "";
  const payload = { action, ...extra };
  if (runId && ["pause", "resume", "stop", "stop_now", "restart"].includes(action) && payload.expect_run_id === undefined) {
    payload.expect_run_id = runId;
  }
  state.busyAction = true;
  if (state.detail) renderControls(state.detail);
  try {
    const res = await apiFetch(`/api/projects/${encodeURIComponent(scope.projectId)}/control`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (!scope.projectCurrent()) return;
    showAlert("ok", res.message || (res.output ? res.output.split("\n")[0] : `Action ${action} accepted.`));
    await refreshAll();
  } catch (err) {
    reportMutationError(scope, err.message);
  } finally {
    state.busyAction = false;
    if (state.detail) renderControls(state.detail);
  }
}

async function sendWorkspaceAction(action, expectHead = "") {
  if (!state.selectedId || state.busyAction) return;
  state.busyAction = true;
  if (state.detail) renderGitPanel(state.detail);
  try {
    await apiFetch(`/api/projects/${encodeURIComponent(state.selectedId)}/workspace`, {
      method: "POST",
      body: JSON.stringify({ action, expect_head: expectHead }),
    });
    showAlert("ok", `Workspace ${action} succeeded.`);
    await refreshAll();
  } catch (err) {
    showAlert("error", err.message);
  } finally {
    state.busyAction = false;
    if (state.detail) renderGitPanel(state.detail);
  }
}

async function sendItemAction(label, action, reason = "") {
  if (!state.selectedId) return;
  const projectId = state.selectedId;
  const generation = state.drawerGeneration;
  const mode = state.drawerMode;
  const hadDrawer = Boolean(mode && !$("drawer-backdrop").hidden);
  const mutationUiIsCurrent = () => state.selectedId === projectId
    && (!hadDrawer || drawerRequestIsCurrent(generation, mode, projectId));
  if ((action === "dismiss" || action === "defer") && !reason.trim()) {
    const gerund = action === "defer" ? "deferring" : "dismissing";
    reportError(`Enter a concrete reason before ${gerund} ${label}.`);
    return;
  }
  try {
    await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/items/${encodeURIComponent(label)}/action`, {
      method: "POST",
      body: JSON.stringify({ action, reason: reason.trim() }),
    });
    if (!mutationUiIsCurrent()) return;
    if (hadDrawer) closeDrawer();
    showAlert("ok", `${label}: ${action} recorded.`);
    await refreshAll();
  } catch (err) {
    if (!mutationUiIsCurrent()) return;
    reportError(err.message);
  }
}

/* Polling & Loading */
async function refreshSelected() {
  if (!state.selectedId) return;
  const pid = state.selectedId;
  const seq = ++state.reqSeq.selected;
  const drawerGeneration = state.drawerGeneration;
  try {
    const calls = [
      apiFetch(`/api/projects/${encodeURIComponent(pid)}/state`),
      fetchActiveTabData({ auto: true }),
      fetchCommitsData({ auto: true }),
    ];
    if (state.drawerMode === "deploy") {
      calls.push(apiFetch(`/api/projects/${encodeURIComponent(pid)}/deploy`));
    }
    const results = await Promise.all(calls);
    if (seq !== state.reqSeq.selected || state.selectedId !== pid) return; // Stale response after project switch.
    state.detail = results[0];
    try {
      renderAll();
      if (state.drawerMode === "deploy" && results[3] && drawerGeneration === state.drawerGeneration) {
        state.deploy = results[3];
        const sig = deploySignature(results[3]);
        if (sig !== state.deploySig) {
          renderDeployDrawer(results[3]);
        }
      }
    } catch (renderError) {
      showFatalError(`render failed: ${renderError && renderError.message ? renderError.message : String(renderError)}`);
      return;
    }
  } catch (err) {
    if (seq !== state.reqSeq.selected || state.selectedId !== pid) return;
    if (!state.detail) {
      showFatalError(err.message || String(err));
    } else {
      $("sync-meta").textContent = "Reconnecting...";
    }
  }
}

async function refreshAll() {
  if (state.pollInFlight) return;
  state.pollInFlight = true;
  try {
    const [list, deepseek, update] = await Promise.all([
      apiFetch("/api/projects"),
      apiFetch("/api/deepseek/peak").catch(() => null),
      apiFetch("/api/update/status").catch(() => null),
    ]);
    state.masterVersion = list.master_version || "";
    state.projects = list.projects || [];
    if (deepseek && typeof deepseek.now_ms === "number") {
      state.deepseek = { ...deepseek, fetchedAtMs: Date.now() };
    }
    if (update) {
      state.update = update;
      const job = update.job;
      if (state.updateApplying) {
        if (job && job.state === "done" && job.target === state.updateApplying) {
          window.location.reload();
          return;
        }
        if (job && job.state === "failed" && job.target === state.updateApplying) {
          state.updateApplying = null;
          state.updateNotice = job.error || `Update to v${job.target} failed`;
          showAlert("error", state.updateNotice);
        }
      }
      if (!state.updateApplying && job && ["applying", "restarting"].includes(job.state)) {
        state.updateApplying = job.target;
        if (job.state === "restarting") pollUpdateRestart(job.target);
      }
    }
    renderDeepSeek();
    renderUpdate();
    $("master-version").textContent = `v${state.masterVersion}`;

    if (!state.projects.length) {
      clearSelectedProjectView();
      state.selectedId = null;
      resetViewsForProject();
      $("loading-view").hidden = true;
      $("cockpit").hidden = true;
      $("error-view").hidden = true;
      $("empty-view").hidden = false;
      return;
    }

    const params = new URLSearchParams(window.location.search);
    const wanted = params.get("project");
    const ids = new Set(state.projects.map((p) => p.id));
    if (!state.selectedId || !ids.has(state.selectedId)) {
      const previousId = state.selectedId;
      if (previousId && !ids.has(previousId)) clearSelectedProjectView();
      state.selectedId = wanted && ids.has(wanted) ? wanted : state.projects[0].id;
      if (previousId !== state.selectedId) resetViewsForProject();
    }
    renderProjectNav();
    await refreshSelected();
  } catch (err) {
    if (!state.detail) {
      showFatalError(err.message || String(err));
    } else {
      $("sync-meta").textContent = "Reconnecting...";
    }
  } finally {
    state.pollInFlight = false;
  }
}

function startPolling() {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(() => {
    if (!document.hidden) {
      refreshAll();
    }
  }, 3000);
  if (state.deepseekTimer) clearInterval(state.deepseekTimer);
  state.deepseekTimer = setInterval(() => {
    if (!document.hidden) {
      renderDeepSeek();
    }
  }, 15000);
}

/* Tab bar horizontal overflow cue */
function updateTabOverflowCue() {
  const wrap = $("tab-bar-wrap");
  const bar = $("work-tabs");
  if (!wrap || !bar) return;
  const overflowing = bar.scrollWidth > bar.clientWidth + 1;
  wrap.classList.toggle("tab-overflow", overflowing);
  wrap.classList.toggle("tab-at-start", bar.scrollLeft <= 2);
  wrap.classList.toggle("tab-at-end", !overflowing || bar.scrollLeft + bar.clientWidth >= bar.scrollWidth - 2);
}

/* Keyboard focus trap for open drawers and modals */
function trapFocus(ev, container) {
  if (ev.key !== "Tab" || !container) return;
  const focusables = [...container.querySelectorAll(
    'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
  )].filter((el) => el.offsetParent !== null);
  if (!focusables.length) return;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  if (ev.shiftKey) {
    if (document.activeElement === first || !container.contains(document.activeElement)) {
      ev.preventDefault();
      last.focus();
    }
  } else if (document.activeElement === last || !container.contains(document.activeElement)) {
    ev.preventDefault();
    first.focus();
  }
}

/* Wire events */
function init() {
  initTheme();

  $("btn-theme").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    setTheme(cur === "dark" ? "light" : "dark");
  });

  $("btn-refresh").addEventListener("click", () => refreshAll());
  $("btn-deepseek").addEventListener("click", () => toggleDeepSeekGuard());
  $("btn-retry-load").addEventListener("click", () => refreshAll());
  $("btn-add-item").addEventListener("click", (ev) => openAddModal(ev.currentTarget));
  $("btn-install-repo").addEventListener("click", (ev) => openInstallModal(ev.currentTarget));
  $("btn-run-doctor").addEventListener("click", (ev) => runDoctor(ev.currentTarget));
  $("btn-preview-reconcile").addEventListener("click", (ev) => openReconcilePreview(ev.currentTarget));
  $("project-select").addEventListener("change", (ev) => selectProject(ev.target.value));
  $("update-area").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-update-action]");
    if (!btn || btn.disabled) return;
    if (btn.dataset.updateAction === "check") checkUpdatesNow();
    else if (btn.dataset.updateAction === "apply") applyMasterUpdate();
  });

  const onCommitSearch = debounce(async () => {
    state.views.commits.q = $("commits-search").value;
    state.views.commits.page = 1;
    await fetchCommitsData();
    renderCommits();
  });
  $("commits-search").addEventListener("input", onCommitSearch);

  for (const btn of $("work-tabs").querySelectorAll(".tab-btn")) {
    btn.addEventListener("click", async () => {
      state.activeTab = btn.dataset.tab;
      if (state.detail) {
        ensureTabShell(state.activeTab);
        renderActiveTabData();
      }
      try {
        await fetchActiveTabData();
        renderActiveTabData();
      } catch {
        // Handled on next poll.
      }
    });
  }

  $("halt-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const reason = $("halt-reason").value.trim();
    if (!reason) {
      showAlert("error", "Enter a concrete reason before clearing the blocker.");
      $("halt-reason").focus();
      return;
    }
    sendControl("retry", { reason, auto_start: true });
    $("halt-reason").value = "";
  });

  $("btn-retry-only").addEventListener("click", () => {
    const reason = $("halt-reason").value.trim();
    if (!reason) {
      showAlert("error", "Enter a concrete reason before clearing the blocker.");
      $("halt-reason").focus();
      return;
    }
    sendControl("retry", { reason, auto_start: false });
    $("halt-reason").value = "";
  });

  $("btn-abandon").addEventListener("click", () => {
    const reason = $("halt-reason").value.trim();
    if (!reason) {
      showAlert("error", "Enter a concrete reason before abandoning the checkpoint.");
      $("halt-reason").focus();
      return;
    }
    sendControl("abandon", { reason });
    $("halt-reason").value = "";
  });

  $("btn-close-drawer").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", (ev) => {
    if (ev.target === $("drawer-backdrop")) closeDrawer();
  });

  $("btn-close-add").addEventListener("click", closeAddModal);
  $("btn-cancel-add").addEventListener("click", closeAddModal);
  $("add-modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target === $("add-modal-backdrop")) closeAddModal();
  });

  $("btn-close-install").addEventListener("click", closeInstallModal);
  $("btn-cancel-install").addEventListener("click", closeInstallModal);
  $("install-modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target === $("install-modal-backdrop")) closeInstallModal();
  });
  $("install-repo-select").addEventListener("change", (ev) => applySelectedInstallRepo(ev.target.value));
  $("btn-add-check").addEventListener("click", () => addInstallCheckRow("", ""));

  $("install-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const errEl = $("install-form-error");
    errEl.hidden = true;
    const submitBtn = $("btn-submit-install");
    const oldLabel = submitBtn.textContent;
    const projectPath = $("install-project-path").value.trim();
    const scope = $("install-scope").value.split(",").map((s) => s.trim()).filter(Boolean);
    const checks = [...$("install-checks").querySelectorAll(".check-row")]
      .map((row) => ({
        name: row.querySelector(".check-name").value.trim(),
        command: row.querySelector(".check-cmd").value.trim().split(/\s+/).filter(Boolean),
      }))
      .filter((c) => c.name && c.command.length);
    const payload = {
      project_path: projectPath,
      directory: $("install-directory").value.trim() || "loop",
      goal: $("install-goal").value.trim(),
      scope,
      checks,
      isolated_worktree: $("install-isolated").checked,
      add_git_exclude: $("install-exclude").checked,
    };
    const profile = $("install-profile").value;
    const provider = $("install-provider").value.trim();
    const model = $("install-model").value.trim();
    const reasoning = $("install-reasoning").value.trim();
    const maxTurns = $("install-max-turns").value.trim();
    if (profile) payload.agent = { profile };
    if (provider || model || reasoning || maxTurns) {
      payload.agent = { ...(payload.agent || {}), provider, model, reasoning };
      if (maxTurns) payload.agent.max_turns = Number(maxTurns);
    }
    const svcBlock = $("install-service-block");
    if (!svcBlock.hidden && $("install-deploy-toggle").checked) {
      let restart = [];
      try {
        restart = JSON.parse(svcBlock.dataset.restart || "[]");
      } catch {
        restart = [];
      }
      if (restart.length) {
        payload.create_deploy_json = true;
        payload.deploy = {
          name: `${svcBlock.dataset.title || "service"} live service`,
          restart_command: restart,
          restart_name: svcBlock.dataset.title || restart[restart.length - 1],
          health_url: svcBlock.dataset.health || "",
        };
      }
    }
    submitBtn.disabled = true;
    submitBtn.textContent = "Installing...";
    try {
      const res = await apiFetch("/api/install", { method: "POST", body: JSON.stringify(payload) });
      closeInstallModal();
      await refreshAll();
      if (res.project_id) selectProject(res.project_id);
      showAlert("ok", `Installed ${payload.directory} (v${res.version}) in ${projectPath}.`);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = oldLabel;
    }
  });

  $("add-item-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!state.selectedId) return;
    const errEl = $("add-form-error");
    errEl.hidden = true;
    const submitBtn = $("btn-submit-add");
    submitBtn.disabled = true;
    try {
      const fd = new FormData(ev.target);
      const res = await apiFetch(`/api/projects/${encodeURIComponent(state.selectedId)}/items`, {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fd.entries())),
      });
      closeAddModal();
      showAlert("ok", `Queued ${res.label}.`);
      await refreshAll();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.hidden = false;
    } finally {
      submitBtn.disabled = false;
    }
  });

  document.addEventListener("keydown", (ev) => {
    const drawerOpen = !$("drawer-backdrop").hidden;
    const addOpen = !$("add-modal-backdrop").hidden;
    const installOpen = !$("install-modal-backdrop").hidden;
    if (ev.key === "Escape") {
      if (installOpen) {
        closeInstallModal();
        return;
      }
      if (addOpen) {
        closeAddModal();
        return;
      }
      if (drawerOpen) {
        closeDrawer();
      }
      return;
    }
    if (ev.key === "Tab") {
      if (installOpen) trapFocus(ev, $("install-modal-panel"));
      else if (addOpen) trapFocus(ev, $("add-modal-panel"));
      else if (drawerOpen) trapFocus(ev, $("drawer-panel"));
    }
  });

  $("work-tabs").addEventListener("scroll", updateTabOverflowCue);
  window.addEventListener("resize", updateTabOverflowCue);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshAll();
    }
  });

  renderUpdate();
  refreshAll();
  startPolling();
}

init();
