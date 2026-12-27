"use strict";

const state = {
  settings: {},
  tasks: [],
  counts: {},
  queueRunning: false,
  stageFilter: "all",
  search: "",
  activeDiskField: null,
  browsePath: "",
  pendingCsv: null, // { file?: File, workspaceFile?: string }
  ws: null,
  pollTimer: null,
};

const STAGE_LABELS = {
  queued: ["В очереди", ""],
  downloading: ["Скачивание", "info"],
  transcoding: ["Сжатие", "info"],
  extracting: ["Стиллы", "info"],
  cleaning: ["Очистка", "info"],
  completed: ["Готово", "ok"],
  skipped: ["Пропущено", "warn"],
  failed: ["Ошибка", "err"],
  paused: ["Пауза", "warn"],
};

const PROVIDER_TITLES = {
  kinopub: "Kinopub (kino.watch)",
  rutracker: "RuTracker (Торренты)",
  kinogo: "Kinogo / Web / HLS",
  generic: "Прочие сайты (Cookies)",
};

const $ = (id) => document.getElementById(id);

function showAlert(msg) {
  $("globalAlertText").textContent = msg;
  $("globalAlert").classList.remove("hidden");
}

function hideAlert() {
  $("globalAlert").classList.add("hidden");
}

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) {
    throw new Error((data && (data.detail || data.error)) || `HTTP ${res.status}`);
  }
  return data;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// System status & FFmpeg
async function loadSystemStatus() {
  try {
    const data = await api("/api/system/status");
    const gv = data.git_version || {};
    $("gitBadge").textContent = `${gv.tag || "dev"} · ${gv.branch || "?"} (${gv.commit || "?"})`;

    const ffOk = data.binaries && data.binaries.ffmpeg_ok;
    $("ffmpegDot").className = "dot " + (ffOk ? "ok" : "err");
    if (data.ffmpeg_install && data.ffmpeg_install.busy) {
      $("ffmpegLabel").textContent = data.ffmpeg_install.message || "Установка FFmpeg...";
      $("installFfmpegBtn").classList.add("hidden");
    } else if (ffOk) {
      const a2 = data.binaries.aria2c_ok ? " · aria2c ✓" : "";
      $("ffmpegLabel").textContent = `FFmpeg ✓${a2}`;
      $("installFfmpegBtn").classList.add("hidden");
    } else {
      $("ffmpegLabel").textContent = "FFmpeg не найден";
      $("installFfmpegBtn").classList.remove("hidden");
    }

    renderDiskMeta("disk1", data.disks.disk1);
    renderDiskMeta("disk2", data.disks.disk2);
    renderDiskMeta("disk3", data.disks.disk3);

    $("vaultBadge").textContent =
      data.vault_backend === "keyring" ? "Keyring ОС ✓" : "Локальное шифрование Fernet ✓";

    updateQueueState(data.queue);
  } catch (err) {
    showAlert(`Ошибка статуса системы: ${err.message}`);
  }
}

function renderDiskMeta(key, info) {
  const el = $(`${key}Meta`);
  if (!info || !info.path) {
    el.textContent = "Не задан";
    return;
  }
  const free = info.free_gb ?? 0;
  const total = info.total_gb ?? 0;
  const exists = info.exists ? "✓" : "будет создана";
  el.textContent = `Свободно ${free} ГБ из ${total} ГБ (${exists})`;
}

async function installFfmpeg() {
  try {
    $("installFfmpegBtn").disabled = true;
    $("ffmpegLabel").textContent = "Запускаю загрузку FFmpeg...";
    await api("/api/system/install-ffmpeg", { method: "POST" });
  } catch (err) {
    showAlert(err.message);
    $("installFfmpegBtn").disabled = false;
  }
}

// VPN / External IP
async function loadVpnStatus() {
  try {
    $("vpnLabel").textContent = "Проверка IP...";
    const net = await api("/api/network/vpn");
    if (net.error && !net.ip) {
      $("vpnDot").className = "dot warn";
      $("vpnLabel").textContent = "IP недоступен";
      return;
    }
    const loc = net.country_code ? ` (${net.country_code})` : "";
    const vpnTag = net.vpn_likely_active ? " · VPN" : "";
    $("vpnLabel").textContent = `${net.ip}${loc}${vpnTag}`;
    if (!net.vpn_ok) {
      $("vpnDot").className = "dot err";
      showAlert(net.reason || "VPN не активен!");
    } else if (net.vpn_likely_active) {
      $("vpnDot").className = "dot ok";
    } else {
      $("vpnDot").className = "dot warn";
    }
  } catch {
    $("vpnDot").className = "dot warn";
    $("vpnLabel").textContent = "IP: ошибка";
  }
}

async function rememberHomeIp() {
  try {
    const res = await api("/api/network/remember-home-ip", { method: "POST" });
    showAlert(`Домашний IP сохранён: ${res.home_ip}. Теперь включите VPN и нажмите «↻» в шапке.`);
    await loadVpnStatus();
  } catch (err) {
    showAlert(err.message);
  }
}

// Settings
async function loadSettings() {
  const s = await api("/api/settings");
  state.settings = s;
  $("disk1Input").value = s.disk1_path || "";
  $("disk2Input").value = s.disk2_path || "";
  $("disk3Input").value = s.disk3_path || "";
  $("chkDeleteSource").checked = !!s.delete_source_after_processing;
  $("chkTonemapHdr").checked = !!s.tonemap_hdr_to_sdr;
  $("chkOverwrite").checked = !!s.overwrite_existing;
  $("chkVpnGuard").checked = !!s.vpn_require_active;
}

async function saveSettings() {
  try {
    const payload = {
      disk1_path: $("disk1Input").value.trim(),
      disk2_path: $("disk2Input").value.trim(),
      disk3_path: $("disk3Input").value.trim(),
      delete_source_after_processing: $("chkDeleteSource").checked,
      tonemap_hdr_to_sdr: $("chkTonemapHdr").checked,
      overwrite_existing: $("chkOverwrite").checked,
      vpn_require_active: $("chkVpnGuard").checked,
    };
    state.settings = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    hideAlert();
    await loadSystemStatus();
    await loadVpnStatus();
    showAlert("Настройки дисков и обработки сохранены.");
  } catch (err) {
    showAlert(`Ошибка сохранения: ${err.message}`);
  }
}

// Folder Picker Modal
async function openFolderPicker(diskKey) {
  state.activeDiskField = diskKey;
  $("folderModalTitle").textContent = `Выбор папки для ${diskKey.toUpperCase()}`;
  $("folderModal").classList.remove("hidden");
  const cur = $(`${diskKey}Input`).value.trim();
  await browseTo(cur || "");
}

async function browseTo(pathStr) {
  try {
    const data = await api(`/api/fs/browse?path=${encodeURIComponent(pathStr)}`);
    state.browsePath = data.current || "";
    $("folderCurrentPath").value = state.browsePath || "Выберите диск / том";
    $("folderUpBtn").disabled = !data.parent;
    $("folderUpBtn").dataset.parent = data.parent || "";

    $("rootsBar").innerHTML = (data.roots || [])
      .map(
        (r) =>
          `<button class="btn-mini" type="button" data-root="${escapeHtml(r.path)}">${escapeHtml(r.name)} (${r.free_gb} ГБ)</button>`
      )
      .join("");
    $("rootsBar").querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => browseTo(b.dataset.root));
    });

    const list = data.entries || [];
    $("folderList").innerHTML = list.length
      ? list
          .map(
            (e) =>
              `<div class="folder-item" data-path="${escapeHtml(e.path)}">📁 <span>${escapeHtml(e.name)}</span></div>`
          )
          .join("")
      : `<div class="muted" style="padding:12px;">Нет вложенных папок</div>`;
    $("folderList").querySelectorAll(".folder-item").forEach((el) => {
      el.addEventListener("click", () => browseTo(el.dataset.path));
    });
  } catch {
    if (pathStr) await browseTo("");
  }
}

async function createSubfolder() {
  const name = $("newFolderName").value.trim();
  if (!name || !state.browsePath) return;
  try {
    const res = await api("/api/fs/mkdir", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: state.browsePath, name }),
    });
    $("newFolderName").value = "";
    await browseTo(res.path);
  } catch (err) {
    showAlert(err.message);
  }
}

// Credentials / Providers
async function loadCredentials() {
  const data = await api("/api/credentials");
  const list = data.providers || [];
  $("providersList").innerHTML = list
    .map((p) => {
      const status = p.configured
        ? `<span class="tag ok">Подключено</span>`
        : `<span class="tag warn">Нужен вход</span>`;
      const parts = [];
      if (p.has_api_token) parts.push("API-токен");
      if (p.has_username) parts.push(`логин: ${escapeHtml(p.username)}`);
      if (p.has_cookies) parts.push(`cookies: ${p.cookie_count}`);
      const sub = parts.length ? parts.join(" · ") : "Нет сохранённых данных входа";
      return `
        <div class="provider-card">
          <div>
            <div class="provider-title">${escapeHtml(PROVIDER_TITLES[p.provider] || p.provider)} ${status}</div>
            <div class="provider-sub">${sub}</div>
          </div>
          <div style="display:flex; gap:6px;">
            ${
              p.login_url
                ? `<a class="btn btn-secondary" href="${escapeHtml(p.login_url)}" target="_blank" rel="noopener">Открыть сайт</a>`
                : ""
            }
            <button class="btn btn-primary" type="button" data-auth="${escapeHtml(p.provider)}">Настроить</button>
          </div>
        </div>
      `;
    })
    .join("");
  $("providersList").querySelectorAll("[data-auth]").forEach((btn) => {
    btn.addEventListener("click", () => openAuthModal(btn.dataset.auth));
  });
}

function openAuthModal(provider) {
  $("authModalTitle").textContent = `Вход: ${PROVIDER_TITLES[provider] || provider}`;
  const body = $("authModalBody");

  const deviceSection =
    provider === "kinopub"
      ? `
      <div class="auth-section">
        <h4>Быстрая привязка устройства Kinopub (OAuth API)</h4>
        <p class="muted">Получите код, подтвердите его в кабинете Kinopub и нажмите «Проверить».</p>
        <div id="kpDeviceArea"></div>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-primary" id="kpGetCodeBtn" type="button">Получить код</button>
          <button class="btn btn-secondary hidden" id="kpPollBtn" type="button">Я подтвердил — проверить</button>
        </div>
      </div>`
      : "";

  body.innerHTML = `
    ${deviceSection}
    <div class="auth-section">
      <h4>Подхватить Cookies из браузера (1 клик)</h4>
      <p class="muted">Сначала откройте сайт и войдите в аккаунт в браузере, затем выберите браузер:</p>
      <div class="input-group">
        <select id="browserSelect">
          <option value="chrome">Google Chrome</option>
          <option value="edge">Microsoft Edge</option>
          <option value="firefox">Firefox</option>
          <option value="safari">Safari (macOS)</option>
          <option value="brave">Brave</option>
        </select>
        <button class="btn btn-primary" id="grabCookiesBtn" type="button">Подхватить</button>
      </div>
    </div>

    <div class="auth-section">
      <h4>Или введите данные вручную</h4>
      <div style="display:flex; flex-direction:column; gap:8px;">
        <input type="text" id="credToken" placeholder="API-токен (если есть)" />
        <input type="text" id="credUser" placeholder="Логин (для RuTracker / сайтов)" />
        <input type="password" id="credPass" placeholder="Пароль" />
        <textarea id="credCookies" rows="4" placeholder="Вставьте cookies.txt (Netscape / JSON) или строку Cookie: a=b; c=d"></textarea>
      </div>
      <div style="display:flex; justify-content:space-between; margin-top:10px;">
        <button class="btn btn-danger" id="deleteCredBtn" type="button">Удалить данные</button>
        <button class="btn btn-primary" id="saveCredBtn" type="button">Сохранить</button>
      </div>
    </div>
    <div id="authMsg" class="muted"></div>
  `;

  $("authModal").classList.remove("hidden");

  if ($("kpGetCodeBtn")) {
    $("kpGetCodeBtn").addEventListener("click", async () => {
      try {
        $("authMsg").textContent = "Запрашиваю код у Kinopub...";
        const res = await api("/api/credentials/kinopub/device-code", { method: "POST" });
        $("kpDeviceArea").innerHTML = `
          <div class="code-box">${escapeHtml(res.user_code)}</div>
          <div class="muted" style="text-align:center;">
            Подтвердите на <a href="${escapeHtml(res.verification_uri)}" target="_blank" rel="noopener" style="color:#7dd3fc;">${escapeHtml(res.verification_uri)}</a>
          </div>
        `;
        $("kpPollBtn").classList.remove("hidden");
        $("authMsg").textContent = "Введите этот код в личном кабинете Kinopub.";
      } catch (err) {
        $("authMsg").textContent = `Ошибка: ${err.message}`;
      }
    });
    $("kpPollBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/credentials/kinopub/device-poll", { method: "POST" });
        if (res.authorized) {
          $("authMsg").textContent = "Успешно авторизовано!";
          await loadCredentials();
          setTimeout(() => $("authModal").classList.add("hidden"), 600);
        } else {
          $("authMsg").textContent = `Ожидание подтверждения (${res.status})...`;
        }
      } catch (err) {
        $("authMsg").textContent = `Ошибка: ${err.message}`;
      }
    });
  }

  $("grabCookiesBtn").addEventListener("click", async () => {
    try {
      const browser = $("browserSelect").value;
      $("authMsg").textContent = `Читаю cookies из ${browser}...`;
      const res = await api(`/api/credentials/${provider}/browser-cookies`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ browser }),
      });
      $("authMsg").textContent = `Сохранено cookies: ${res.count} шт.`;
      await loadCredentials();
    } catch (err) {
      $("authMsg").textContent = `Ошибка: ${err.message}`;
    }
  });

  $("saveCredBtn").addEventListener("click", async () => {
    try {
      await api(`/api/credentials/${provider}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_token: $("credToken").value.trim(),
          username: $("credUser").value.trim(),
          password: $("credPass").value,
          cookies_raw: $("credCookies").value,
        }),
      });
      $("authMsg").textContent = "Сохранено в зашифрованное хранилище!";
      await loadCredentials();
    } catch (err) {
      $("authMsg").textContent = `Ошибка: ${err.message}`;
    }
  });

  $("deleteCredBtn").addEventListener("click", async () => {
    await api(`/api/credentials/${provider}`, { method: "DELETE" });
    await loadCredentials();
    $("authModal").classList.add("hidden");
  });
}

// CSV Workspace & Preview
async function loadWorkspaceCsvs() {
  const data = await api("/api/csv/workspace-files");
  const files = data.files || [];
  $("workspaceCsvList").innerHTML = files.length
    ? files
        .map(
          (f) =>
            `<button class="csv-chip" type="button" data-file="${escapeHtml(f.name)}"><span>📄 ${escapeHtml(f.name)}</span><span class="muted">${f.size_kb} КБ</span></button>`
        )
        .join("")
    : `<div class="muted">В корне папки проекта CSV-файлы не найдены</div>`;
  $("workspaceCsvList").querySelectorAll(".csv-chip").forEach((btn) => {
    btn.addEventListener("click", () => previewCsv({ workspaceFile: btn.dataset.file }));
  });
}

async function previewCsv(source) {
  try {
    state.pendingCsv = source;
    const fd = new FormData();
    if (source.file) fd.append("file", source.file);
    if (source.workspaceFile) fd.append("workspace_file", source.workspaceFile);
    const data = await api("/api/csv/preview", { method: "POST", body: fd });
    const c = data.counts || {};
    $("prevFileName").textContent = data.filename;
    $("prevSchemaTag").textContent = `схема: ${data.detected_schema} · ${data.encoding} · «${data.delimiter}»`;
    $("prevStats").innerHTML = [
      ["Всего строк", c.total, ""],
      ["Со ссылками", c.actionable, "ok"],
      ["Подтверждённые", c.ready_verified, "ok"],
      ["Проверить / вероятно", c.ready_needs_check, "warn"],
      ["Уже готово (дедуп)", c.already_completed, "info"],
      ["Аудио без видео", c.skipped_non_video, "warn"],
      ["Без ссылок", c.skipped_no_source, ""],
    ]
      .map(
        ([lbl, val, cls]) =>
          `<div class="stat-item"><div class="stat-val ${cls ? `tag ${cls}` : ""}" style="margin:0; padding:0; border:0; background:none;">${val ?? 0}</div><div class="stat-lbl">${lbl}</div></div>`
      )
      .join("");
    $("csvPreviewBox").classList.remove("hidden");
  } catch (err) {
    showAlert(`Ошибка разбора CSV: ${err.message}`);
  }
}

async function importCsv() {
  if (!state.pendingCsv) return;
  try {
    $("importCsvBtn").disabled = true;
    const fd = new FormData();
    if (state.pendingCsv.file) fd.append("file", state.pendingCsv.file);
    if (state.pendingCsv.workspaceFile) fd.append("workspace_file", state.pendingCsv.workspaceFile);
    fd.append("include_needs_check", String($("chkIncludeNeedsCheck").checked));
    fd.append("skip_already_completed", String($("chkSkipCompleted").checked));
    const res = await api("/api/csv/import", { method: "POST", body: fd });
    $("csvPreviewBox").classList.add("hidden");
    showAlert(`Импорт «${res.filename}»: добавлено в очередь ${res.added}, пропущено дублей ${res.skipped}.`);
    await loadTasks();
  } catch (err) {
    showAlert(`Ошибка импорта: ${err.message}`);
  } finally {
    $("importCsvBtn").disabled = false;
  }
}

// Queue & Tasks
async function loadTasks() {
  const q = new URLSearchParams({
    stage: state.stageFilter,
    search: state.search,
    limit: "500",
  });
  const data = await api(`/api/tasks?${q.toString()}`);
  state.tasks = data.tasks || [];
  state.counts = data.counts || {};
  updateQueueState(data.queue);
  renderTasks();
}

function updateQueueState(q) {
  if (!q) return;
  state.queueRunning = !!q.running;
  state.counts = q.counts || state.counts;
  $("startQueueBtn").classList.toggle("hidden", state.queueRunning);
  $("pauseQueueBtn").classList.toggle("hidden", !state.queueRunning);
  const c = state.counts || {};
  $("queueSummary").textContent = `Всего: ${c.total || 0} · Очередь: ${c.queued || 0} · Готово: ${c.completed || 0} · Ошибок: ${c.failed || 0}`;
  if (q.vpn_alert) showAlert(q.vpn_alert);
}

function progressBar(pct, activeStage, targetStage, isErr) {
  const cls = pct >= 100 ? "done" : isErr ? "err" : "";
  const show = pct > 0 || activeStage === targetStage;
  return `
    <div class="progress-wrap"><div class="progress-bar ${cls}" style="width:${Math.min(100, Math.max(0, pct))}%"></div></div>
    <div class="progress-lbl">${show ? `${Math.round(pct)}%` : "—"}</div>
  `;
}

function renderTasks() {
  const tbody = $("tasksBody");
  if (!state.tasks.length) {
    tbody.innerHTML = "";
    $("emptyQueueState").classList.remove("hidden");
    return;
  }
  $("emptyQueueState").classList.add("hidden");
  tbody.innerHTML = state.tasks
    .map((t) => {
      const [lbl, cls] = STAGE_LABELS[t.stage] || [t.stage, ""];
      const badges = [];
      if (t.season && t.episode) badges.push(`<span class="tag info">S${String(t.season).padStart(2, "0")}E${String(t.episode).padStart(2, "0")}</span>`);
      else if (t.is_series) badges.push(`<span class="tag info">Сериал</span>`);
      if (t.was_hdr) badges.push(`<span class="tag warn">HDR→SDR</span>`);
      if (t.source_deleted) badges.push(`<span class="tag ok">Д1 очищен</span>`);
      return `
        <tr>
          <td>
            <strong>${escapeHtml(t.item_id)}</strong>
            <div class="muted">${escapeHtml(t.provider)}</div>
          </td>
          <td>
            <div>${escapeHtml(t.title)} ${t.year ? `<span class="muted">(${t.year})</span>` : ""} ${badges.join(" ")}</div>
            <div class="muted" style="font-size:11px;">${escapeHtml(t.error || t.message || "")}</div>
          </td>
          <td>${progressBar(t.download_progress, t.stage, "downloading", t.stage === "failed" && t.download_progress < 100)}</td>
          <td>${progressBar(t.transcode_progress, t.stage, "transcoding", t.stage === "failed" && t.download_progress >= 100 && t.transcode_progress < 100)}</td>
          <td>${progressBar(t.stills_progress, t.stage, "extracting", t.stage === "failed" && t.transcode_progress >= 100 && t.stills_progress < 100)}</td>
          <td><span class="tag ${cls}">${escapeHtml(lbl)}</span></td>
          <td>
            <div style="display:flex; gap:4px; flex-wrap:wrap;">
              <button class="btn-mini" data-logs="${t.id}" title="Лог">Лог</button>
              ${t.stage === "failed" || t.stage === "paused" || t.stage === "skipped" ? `<button class="btn-mini" data-retry="${t.id}" title="Повторить">↻</button>` : ""}
              <button class="btn-mini" data-del="${t.id}" title="Удалить">✕</button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("[data-logs]").forEach((b) =>
    b.addEventListener("click", () => openLogs(Number(b.dataset.logs)))
  );
  tbody.querySelectorAll("[data-retry]").forEach((b) =>
    b.addEventListener("click", async () => {
      await api(`/api/tasks/${b.dataset.retry}/retry`, { method: "POST" });
      await loadTasks();
    })
  );
  tbody.querySelectorAll("[data-del]").forEach((b) =>
    b.addEventListener("click", async () => {
      await api(`/api/tasks/${b.dataset.del}`, { method: "DELETE" });
      await loadTasks();
    })
  );
}

async function openLogs(taskId) {
  const data = await api(`/api/tasks/${taskId}/logs`);
  const t = data.task;
  $("logsModalTitle").textContent = `Лог: ${t.item_id} — ${t.title}`;
  const lines = (data.logs || []).map((l) => `[${l.created_at}] [${l.level}] ${l.message}`);
  if (t.error) lines.push(`\nПОСЛЕДНЯЯ ОШИБКА: ${t.error}`);
  $("logsContent").textContent = lines.length ? lines.join("\n") : "Записей пока нет.";
  $("logsModal").classList.remove("hidden");
}

// WebSocket live updates
function connectWs() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  state.ws = ws;
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "queue_state") {
        updateQueueState(msg.state);
      } else if (msg.type === "task_updated" && msg.task) {
        const idx = state.tasks.findIndex((x) => x.id === msg.task.id);
        if (idx >= 0) {
          state.tasks[idx] = msg.task;
          renderTasks();
        } else {
          loadTasks();
        }
      } else if (msg.type === "vpn_alert") {
        showAlert(msg.reason || "VPN отключился — очередь остановлена.");
        loadVpnStatus();
      } else if (msg.type === "ffmpeg_install") {
        $("ffmpegLabel").textContent = msg.state.message || "FFmpeg...";
        if (!msg.state.busy) {
          $("installFfmpegBtn").disabled = false;
          loadSystemStatus();
        }
      }
    } catch {
      // ignore malformed messages
    }
  };
  ws.onclose = () => {
    setTimeout(connectWs, 2500);
  };
}

// Events wiring
function bindEvents() {
  $("closeAlertBtn").addEventListener("click", hideAlert);
  $("refreshVpnBtn").addEventListener("click", loadVpnStatus);
  $("installFfmpegBtn").addEventListener("click", installFfmpeg);
  $("saveSettingsBtn").addEventListener("click", saveSettings);
  $("rememberHomeIpBtn").addEventListener("click", rememberHomeIp);

  $("startQueueBtn").addEventListener("click", async () => {
    hideAlert();
    await api("/api/queue/start", { method: "POST" });
    await loadTasks();
  });
  $("pauseQueueBtn").addEventListener("click", async () => {
    await api("/api/queue/pause", { method: "POST" });
    await loadTasks();
  });
  $("retryFailedBtn").addEventListener("click", async () => {
    await api("/api/queue/retry-failed", { method: "POST" });
    await loadTasks();
  });
  $("clearDoneBtn").addEventListener("click", async () => {
    await api("/api/queue/clear-completed", { method: "POST" });
    await loadTasks();
  });

  document.querySelectorAll("[data-pick]").forEach((btn) =>
    btn.addEventListener("click", () => openFolderPicker(btn.dataset.pick))
  );
  $("closeFolderModal").addEventListener("click", () => $("folderModal").classList.add("hidden"));
  $("cancelFolderBtn").addEventListener("click", () => $("folderModal").classList.add("hidden"));
  $("folderUpBtn").addEventListener("click", () => browseTo($("folderUpBtn").dataset.parent || ""));
  $("createFolderBtn").addEventListener("click", createSubfolder);
  $("selectFolderBtn").addEventListener("click", () => {
    if (state.activeDiskField && state.browsePath) {
      $(`${state.activeDiskField}Input`).value = state.browsePath;
    }
    $("folderModal").classList.add("hidden");
  });

  $("closeAuthModal").addEventListener("click", () => $("authModal").classList.add("hidden"));
  $("closeLogsModal").addEventListener("click", () => $("logsModal").classList.add("hidden"));
  $("closePreviewBtn").addEventListener("click", () => $("csvPreviewBox").classList.add("hidden"));
  $("importCsvBtn").addEventListener("click", importCsv);

  // Dropzone
  const dz = $("csvDropzone");
  const fi = $("csvFileInput");
  dz.addEventListener("click", () => fi.click());
  fi.addEventListener("change", () => {
    if (fi.files && fi.files[0]) previewCsv({ file: fi.files[0] });
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer.files && e.dataTransfer.files[0]) {
      previewCsv({ file: e.dataTransfer.files[0] });
    }
  });

  // Tabs & Search
  $("stageTabs").querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      $("stageTabs").querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      state.stageFilter = tab.dataset.stage;
      loadTasks();
    });
  });
  let searchTimer = null;
  $("searchInput").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.search = $("searchInput").value;
      loadTasks();
    }, 250);
  });
}

(async function init() {
  bindEvents();
  await loadSettings();
  await Promise.all([
    loadSystemStatus(),
    loadVpnStatus(),
    loadCredentials(),
    loadWorkspaceCsvs(),
    loadTasks(),
  ]);
  connectWs();
  setInterval(loadSystemStatus, 15000);
})();
