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
  downloaded: ["Ожидает сжатия", "info"],
  transcoding: ["Сжатие", "info"],
  transcoded: ["Ожидает стиллов", "info"],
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

// System status & All-in-One Installer
async function loadSystemStatus() {
  try {
    const data = await api("/api/system/status");
    const gv = data.git_version || {};
    const restartWarn = data.restart_needed ? " ⚠ перезапустите Start_*" : "";
    $("gitBadge").textContent = `${gv.tag || "dev"} · ${gv.branch || "?"} (${gv.commit || "?"})${restartWarn}`;

    const torCount = Number(data.saved_torrents_count || 0);
    const syncBtn = $("syncTorrentsBtn");
    if (syncBtn) {
      syncBtn.classList.toggle("hidden", torCount <= 0);
      syncBtn.textContent = `📂 Из папки .torrent (${torCount})`;
    }

    const b = data.binaries || {};
    const svc = data.services || {};
    const inst = data.components_install || data.ffmpeg_install || {};
    const allOk = !!b.all_ready;
    const isMulti = svc.mode === "multi";
    const multiAllOnline = isMulti ? !!(svc.bittorrent_rpc && svc.transcoder_online && svc.stills_online && b.ffmpeg_ok) : allOk;
    $("ffmpegDot").className = "dot " + (multiAllOnline ? "ok" : b.ffmpeg_ok ? "warn" : "err");

    if (inst.busy) {
      $("ffmpegLabel").textContent = inst.message || "Установка компонентов...";
      $("installAllBtn").classList.add("hidden");
    } else if (isMulti) {
      const bt = svc.bittorrent_rpc ? "✓" : "✗";
      const ff = svc.transcoder_online ? "✓" : "…";
      const st = svc.stills_online ? "✓" : "…";
      $("ffmpegLabel").textContent = `Docker 4×: Web ✓ · BT ${bt} · FFmpeg ${ff} · Стиллы ${st}`;
      $("installAllBtn").classList.add("hidden");
    } else if (allOk) {
      const torLabel = b.aria2c_ok ? "aria2c ✓" : "libtorrent ✓";
      $("ffmpegLabel").textContent = `FFmpeg ✓ · ${torLabel}`;
      $("installAllBtn").classList.add("hidden");
    } else {
      const missing = [];
      if (!b.ffmpeg_ok) missing.push("FFmpeg");
      if (!b.torrent_ready) missing.push("Торренты");
      $("ffmpegLabel").textContent = `Нужна установка: ${missing.join(" + ")}`;
      $("installAllBtn").classList.remove("hidden");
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
  let text = `Свободно ${free} ГБ из ${total} ГБ (${exists})`;
  if (key === "disk1" && free < 15) {
    text += " ⚠ мало места для крупных фильмов (лучше выбрать диск >15 ГБ)";
    el.style.color = "var(--warn, #f59e0b)";
  } else {
    el.style.color = "";
  }
  el.textContent = text;
}

async function installAllComponents() {
  try {
    $("installAllBtn").disabled = true;
    $("ffmpegLabel").textContent = "Запускаю установку компонентов...";
    await api("/api/system/install-all", { method: "POST" });
  } catch (err) {
    showAlert(err.message);
    $("installAllBtn").disabled = false;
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
  if ($("chkOnlySharpest")) $("chkOnlySharpest").checked = !!s.stills_only_sharpest;
  if ($("chkContactSheets")) $("chkContactSheets").checked = !!s.stills_contact_sheets;
  $("chkVpnGuard").checked = !!s.vpn_require_active;
  if ($("parallelDownloadsInput")) $("parallelDownloadsInput").value = String(s.parallel_downloads ?? 2);
  if ($("dlTimeoutMinInput")) $("dlTimeoutMinInput").value = String(Math.max(1, Math.round((s.download_timeout_seconds ?? 1800) / 60)));
  if ($("stallTimeoutMinInput")) $("stallTimeoutMinInput").value = String(Math.max(1, Math.round((s.stall_timeout_seconds ?? 180) / 60)));
  if ($("procTimeoutMinInput")) $("procTimeoutMinInput").value = String(Math.max(1, Math.round((s.processing_timeout_seconds ?? 2700) / 60)));
}

async function saveSettings() {
  try {
    const par = Math.max(1, Math.min(8, Number($("parallelDownloadsInput")?.value || 2)));
    const dlMin = Math.max(1, Math.min(480, Number($("dlTimeoutMinInput")?.value || 30)));
    const stMin = Math.max(1, Math.min(60, Number($("stallTimeoutMinInput")?.value || 3)));
    const prMin = Math.max(1, Math.min(480, Number($("procTimeoutMinInput")?.value || 45)));
    const payload = {
      disk1_path: $("disk1Input").value.trim(),
      disk2_path: $("disk2Input").value.trim(),
      disk3_path: $("disk3Input").value.trim(),
      delete_source_after_processing: $("chkDeleteSource").checked,
      tonemap_hdr_to_sdr: $("chkTonemapHdr").checked,
      overwrite_existing: $("chkOverwrite").checked,
      stills_only_sharpest: $("chkOnlySharpest") ? $("chkOnlySharpest").checked : false,
      stills_contact_sheets: $("chkContactSheets") ? $("chkContactSheets").checked : false,
      vpn_require_active: $("chkVpnGuard").checked,
      parallel_downloads: par,
      download_timeout_seconds: dlMin * 60,
      stall_timeout_seconds: stMin * 60,
      processing_timeout_seconds: prMin * 60,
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
let currentAuthProvider = null;

async function loadCredentials() {
  const data = await api("/api/credentials");
  const list = data.providers || [];
  $("providersList").innerHTML = list
    .map((p) => {
      const status = p.has_active_session
        ? `<span class="tag ok">Сессия активна</span>`
        : p.configured
          ? `<span class="tag warn">Только логин (нужен вход)</span>`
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
  currentAuthProvider = provider;
  const defaultUrls = {
    kinopub: "https://kino.watch/user/login",
    rutracker: "https://rutracker.org/forum/login.php",
    kinogo: "https://mov.kinogo1.biz/",
    generic: "https://",
  };
  const defUrl = defaultUrls[provider] || "";
  $("authModalTitle").textContent = `Вход: ${PROVIDER_TITLES[provider] || provider}`;
  const body = $("authModalBody");

  const deviceSection =
    provider === "kinopub"
      ? `
      <div class="auth-section">
        <h4>📱 Быстрая привязка устройства Kinopub (OAuth API)</h4>
        <p class="muted">Самый надёжный способ для Kinopub: получите код и подтвердите его в кабинете.</p>
        <div id="kpDeviceArea"></div>
        <div style="display:flex; gap:8px;">
          <button class="btn btn-primary" id="kpGetCodeBtn" type="button">Получить код</button>
          <button class="btn btn-secondary hidden" id="kpPollBtn" type="button">Я подтвердил — проверить</button>
        </div>
      </div>`
      : "";

  const rtApiSection =
    provider === "rutracker"
      ? `
      <div class="auth-section">
        <h4>🔌 Torznab API (Jackett / Prowlarr) и Magnet</h4>
        <p class="muted">
          Официальный публичный API <code>api.rutracker.cc/v1</code> проверяется автоматически (сейчас отключён самим трекером).
          Для работы по API можно подключить свой индексер Jackett/Prowlarr — или использовать <code>magnet:</code> ссылки / файлы <code>.torrent</code>.
        </p>
        <div style="display:flex; flex-direction:column; gap:8px;">
          <input type="text" id="rtTorznabUrl" placeholder="Torznab URL (например http://127.0.0.1:9117/api/v2.0/indexers/rutracker/results/torznab/api)" />
          <input type="text" id="rtTorznabKey" placeholder="Torznab API Key" />
          <button class="btn btn-secondary" id="saveRtApiBtn" type="button">Сохранить Torznab API</button>
        </div>
      </div>`
      : "";

  body.innerHTML = `
    <div id="authMsg" class="muted" style="margin-bottom:10px; font-weight:600; color:var(--text);"></div>

    <div class="auth-section" style="border-color: rgba(59,130,246,0.5);">
      <h4>🌐 Способ 1 (Рекомендуется): Отдельное окно браузера</h4>
      <p class="muted">
        <strong>Закрывать ваш основной Chrome НЕ нужно!</strong> Откроется отдельное чистое окно —
        войдите в аккаунт (и при необходимости пройдите капчу), а cookies сохранятся автоматически.
      </p>
      <div style="margin-bottom:8px;">
        <input type="text" id="authLoginUrl" value="${escapeHtml(defUrl)}" placeholder="Адрес страницы входа (https://...)" />
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn btn-primary" id="openBrowserLoginBtn" type="button">🌐 1. Открыть окно входа</button>
        <button class="btn btn-secondary hidden" id="finishBrowserLoginBtn" type="button">✅ 2. Я вошёл — сохранить Cookies</button>
      </div>
    </div>

    ${deviceSection}
    ${rtApiSection}

    <div class="auth-section">
      <h4>🔑 Способ 2: Прямой вход по логину и паролю</h4>
      <div style="display:flex; flex-direction:column; gap:8px;">
        <input type="text" id="credUser" placeholder="Логин / Email" />
        <input type="password" id="credPass" placeholder="Пароль" />
        <button class="btn btn-primary" id="directLoginBtn" type="button">Войти и проверить</button>
      </div>
    </div>

    <div class="auth-section">
      <h4>📂 Способ 3: Загрузить cookies.txt / JSON или API-токен</h4>
      <div style="display:flex; flex-direction:column; gap:8px;">
        <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
          <input type="file" id="cookiesFileInput" accept=".txt,.json" hidden />
          <button class="btn btn-secondary" id="pickCookiesFileBtn" type="button">📂 Выбрать файл cookies.txt / JSON</button>
          <select id="browserSelect" style="width:auto; min-width:145px;">
            <option value="firefox">Из Firefox</option>
            <option value="chrome">Из Chrome (закр.)</option>
            <option value="edge">Из Edge (закр.)</option>
            <option value="safari">Из Safari (macOS)</option>
          </select>
          <button class="btn btn-secondary" id="grabCookiesBtn" type="button">Подхватить</button>
        </div>
        <input type="text" id="credToken" placeholder="API-токен (если есть)" />
        <textarea id="credCookies" rows="3" placeholder="Или вставьте содержимое cookies.txt / JSON / Cookie: ..."></textarea>
      </div>
      <div style="display:flex; justify-content:space-between; margin-top:10px;">
        <button class="btn btn-danger" id="deleteCredBtn" type="button">Удалить данные</button>
        <button class="btn btn-primary" id="saveCredBtn" type="button">Сохранить вручную</button>
      </div>
    </div>
  `;

  $("authModal").classList.remove("hidden");

  // Managed browser window flow (no need to close main Chrome!)
  $("openBrowserLoginBtn").addEventListener("click", async () => {
    try {
      $("openBrowserLoginBtn").disabled = true;
      $("authMsg").textContent = "Открываю отдельное окно браузера для входа...";
      const loginUrl = $("authLoginUrl").value.trim();
      const res = await api(`/api/credentials/${provider}/browser-login/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ login_url: loginUrl }),
      });
      $("finishBrowserLoginBtn").classList.remove("hidden");
      $("authMsg").textContent = `Окно (${res.browser}) открыто! Войдите в аккаунт — cookies подхватятся автоматически, либо нажмите кнопку «2. Я вошёл — сохранить Cookies».`;
    } catch (err) {
      $("authMsg").textContent = `Ошибка: ${err.message}`;
    } finally {
      $("openBrowserLoginBtn").disabled = false;
    }
  });

  $("finishBrowserLoginBtn").addEventListener("click", async () => {
    try {
      $("finishBrowserLoginBtn").disabled = true;
      $("authMsg").textContent = "Считываю cookies из окна браузера...";
      const res = await api(`/api/credentials/${provider}/browser-login/finish`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ login_url: $("authLoginUrl").value.trim() }),
      });
      $("authMsg").textContent = `✅ ${res.message}`;
      $("finishBrowserLoginBtn").classList.add("hidden");
      await loadCredentials();
    } catch (err) {
      $("authMsg").textContent = `Ошибка: ${err.message}`;
    } finally {
      $("finishBrowserLoginBtn").disabled = false;
    }
  });

  // Real verified login/password flow
  $("directLoginBtn").addEventListener("click", async () => {
    const username = $("credUser").value.trim();
    const password = $("credPass").value;
    if (!username || !password) {
      $("authMsg").textContent = "Введите логин и пароль.";
      return;
    }
    try {
      $("directLoginBtn").disabled = true;
      $("authMsg").textContent = "Выполняю вход и проверяю сессию...";
      const res = await api(`/api/credentials/${provider}/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username,
          password,
          login_url: $("authLoginUrl").value.trim(),
        }),
      });
      $("authMsg").textContent = `✅ ${res.message}`;
      await loadCredentials();
    } catch (err) {
      $("authMsg").textContent = `❌ ${err.message}`;
    } finally {
      $("directLoginBtn").disabled = false;
    }
  });

  // Upload cookies.txt / JSON file directly
  $("pickCookiesFileBtn").addEventListener("click", () => $("cookiesFileInput").click());
  $("cookiesFileInput").addEventListener("change", () => {
    const file = $("cookiesFileInput").files && $("cookiesFileInput").files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        await api(`/api/credentials/${provider}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cookies_raw: String(reader.result || "") }),
        });
        $("authMsg").textContent = `✅ Файл «${file.name}» загружен и зашифрован!`;
        await loadCredentials();
      } catch (err) {
        $("authMsg").textContent = `❌ ${err.message}`;
      }
    };
    reader.readAsText(file);
  });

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
          $("authMsg").textContent = "✅ Успешно авторизовано!";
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

  if ($("saveRtApiBtn")) {
    $("saveRtApiBtn").addEventListener("click", async () => {
      try {
        await api("/api/credentials/rutracker", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            api_token: $("rtTorznabKey").value.trim(),
            extra: { torznab_url: $("rtTorznabUrl").value.trim() },
          }),
        });
        $("authMsg").textContent = "✅ Настройки Torznab API сохранены!";
        await loadCredentials();
      } catch (err) {
        $("authMsg").textContent = `❌ ${err.message}`;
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
      $("authMsg").textContent = `✅ Сохранено cookies: ${res.count} шт.`;
      await loadCredentials();
    } catch (err) {
      $("authMsg").textContent = `❌ ${err.message}`;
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
      $("authMsg").textContent = "✅ Сохранено в зашифрованное хранилище!";
      await loadCredentials();
    } catch (err) {
      $("authMsg").textContent = `❌ ${err.message}`;
    }
  });

  $("deleteCredBtn").addEventListener("click", async () => {
    await api(`/api/credentials/${provider}`, { method: "DELETE" });
    await loadCredentials();
    $("authModal").classList.add("hidden");
  });
}

// Built-in + User CSV Catalog & Preview
function renderCatalogChips(containerId, items, isUser) {
  const el = $(containerId);
  if (!items.length) {
    el.innerHTML = `<div class="muted" style="font-size:12px;">${isUser ? "Пока нет добавленных файлов — перетащите CSV слева." : "Нет стартовых CSV."}</div>`;
    return;
  }
  el.innerHTML = items
    .map(
      (f) => `
      <div class="csv-chip" style="padding:5px 8px;">
        <button type="button" data-cat-file="${escapeHtml(f.name)}" data-cat-src="${escapeHtml(f.source)}"
          style="background:none;border:0;color:var(--text);cursor:pointer;display:flex;justify-content:space-between;align-items:center;flex:1;text-align:left;padding:2px 4px;font-size:12px;">
          <span>📄 ${escapeHtml(f.name)}</span>
          <span class="muted" style="margin-left:8px;">${f.size_kb} КБ</span>
        </button>
        ${isUser ? `<button type="button" class="btn-mini" data-del-csv="${escapeHtml(f.name)}" title="Удалить из каталога" style="margin-left:6px;">✕</button>` : ""}
      </div>`
    )
    .join("");
  el.querySelectorAll("[data-cat-file]").forEach((btn) => {
    btn.addEventListener("click", () =>
      previewCsv({ catalogFile: btn.dataset.catFile, catalogSource: btn.dataset.catSrc })
    );
  });
  el.querySelectorAll("[data-del-csv]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/csv/catalog/${encodeURIComponent(btn.dataset.delCsv)}`, { method: "DELETE" });
      await loadWorkspaceCsvs();
    });
  });
}

async function loadWorkspaceCsvs() {
  const data = await api("/api/csv/catalog");
  renderCatalogChips("builtinCsvList", data.builtin || [], false);
  renderCatalogChips("userCsvList", data.user || [], true);
}

function resetTaskFiltersToAll() {
  state.stageFilter = "all";
  state.search = "";
  if ($("searchInput")) $("searchInput").value = "";
  const tabs = $("stageTabs");
  if (tabs) {
    tabs.querySelectorAll(".tab").forEach((t) => {
      t.classList.toggle("active", t.dataset.stage === "all");
    });
  }
}

function formatTorrentItemsSummary(items) {
  if (!Array.isArray(items) || !items.length) return "";
  const labels = items.slice(0, 3).map((it) => `${it.item_id} — ${it.title}`);
  if (items.length > 3) labels.push(`и ещё ${items.length - 3}`);
  return ` (${labels.join(", ")})`;
}

async function isLikelyTorrentFile(file) {
  if (!file) return false;
  if (String(file.name || "").toLowerCase().endsWith(".torrent")) return true;
  try {
    const buf = await file.slice(0, 16).arrayBuffer();
    const head = new TextDecoder("latin1").decode(buf);
    return (
      head.startsWith("d8:announce") ||
      head.startsWith("d13:announce") ||
      head.startsWith("d7:comment") ||
      head.startsWith("d10:created") ||
      head.startsWith("d4:info")
    );
  } catch {
    return false;
  }
}

async function importAllPresets() {
  try {
    $("importAllPresetsBtn").disabled = true;
    const fd = new FormData();
    fd.append("include_needs_check", String($("chkIncludeNeedsCheck").checked));
    fd.append("skip_already_completed", String($("chkSkipCompleted").checked));
    const res = await api("/api/csv/import-all-presets", { method: "POST", body: fd });
    showAlert(`Загружены рабочие списки (${(res.files || []).length} шт.): добавлено ${res.added}, пропущено дублей ${res.skipped}.`);
    resetTaskFiltersToAll();
    await loadTasks();
  } catch (err) {
    showAlert(`Ошибка импорта стартовых CSV: ${err.message}`);
  } finally {
    $("importAllPresetsBtn").disabled = false;
  }
}

async function generateLocalTestDataset() {
  const btn = $("genTestDatasetBtn");
  try {
    if (btn) btn.disabled = true;
    showAlert("Генерирую 8 тестовых видеофайлов разных форматов на Диске 1...");
    const res = await api("/api/test-dataset/generate?duration_sec=6", { method: "POST" });
    const summary = (res.files || []).map((f) => `${f.container_ext} (${f.size_mb} МБ)`).join(", ");
    showAlert(
      `Создан тестовый набор на Диске 1 (${res.disk1_path}): ${res.count} файлов, ${res.total_size_mb} МБ · ${summary}. Нажмите «▶ Запустить очередь» для сквозной проверки!`
    );
    resetTaskFiltersToAll();
    await loadTasks();
    await loadSystemStatus();
  } catch (err) {
    showAlert(`Ошибка генерации тестового набора: ${err.message}`);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function uploadTorrentFiles(files) {
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  try {
    showAlert("Загружаю и проверяю .torrent...");
    const res = await api("/api/torrents/upload", { method: "POST", body: fd });
    const savedCount = (res.saved || []).length;
    if (!savedCount) {
      showAlert("Файл не распознан как корректный .torrent.");
      return;
    }
    const details = formatTorrentItemsSummary(res.items);
    const parts = [`Загружено .torrent: ${savedCount} шт.`];
    if (res.created) parts.push(`добавлено задач: ${res.created}`);
    if (res.requeued) parts.push(`возвращено из ошибок: ${res.requeued}`);
    if (res.already_queued) parts.push(`уже в очереди: ${res.already_queued}`);
    if (res.invalid) parts.push(`пропущено некорректных: ${res.invalid}`);
    showAlert(`${parts.join(" · ")}${details}.`);
    resetTaskFiltersToAll();
    await loadTasks();
    await loadSystemStatus();
  } catch (err) {
    showAlert(`Ошибка загрузки .torrent: ${err.message}`);
  }
}

async function syncSavedTorrents() {
  try {
    if ($("syncTorrentsBtn")) $("syncTorrentsBtn").disabled = true;
    showAlert("Проверяю сохранённые .torrent в папке...");
    const res = await api("/api/torrents/sync", { method: "POST" });
    const details = formatTorrentItemsSummary(res.items);
    showAlert(
      `Проверено .torrent: ${res.scanned || 0} · Добавлено: ${res.created || 0} · Возвращено: ${res.requeued || 0} · Уже в очереди: ${res.already_queued || 0}${details}.`
    );
    resetTaskFiltersToAll();
    await loadTasks();
    await loadSystemStatus();
  } catch (err) {
    showAlert(`Ошибка синхронизации .torrent: ${err.message}`);
  } finally {
    if ($("syncTorrentsBtn")) $("syncTorrentsBtn").disabled = false;
  }
}

async function handleDroppedOrPickedFiles(fileList) {
  const all = Array.from(fileList || []);
  if (!all.length) return;
  const torrents = [];
  const csvs = [];
  for (const f of all) {
    if (await isLikelyTorrentFile(f)) torrents.push(f);
    else csvs.push(f);
  }
  if (torrents.length) {
    await uploadTorrentFiles(torrents);
  }
  if (csvs.length) {
    await previewCsv({ file: csvs[0] });
  }
}

async function previewCsv(source) {
  try {
    state.pendingCsv = source;
    const fd = new FormData();
    if (source.file) {
      fd.append("file", source.file);
      fd.append("save_to_library", "true");
    }
    if (source.catalogFile) {
      fd.append("catalog_file", source.catalogFile);
      fd.append("catalog_source", source.catalogSource || "");
    }
    const data = await api("/api/csv/preview", { method: "POST", body: fd });
    if (data.saved_to_library) {
      state.pendingCsv = { catalogFile: data.saved_to_library, catalogSource: "user" };
      await loadWorkspaceCsvs();
    }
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
    if (source.file && String(err.message || "").toLowerCase().includes(".torrent")) {
      await uploadTorrentFiles([source.file]);
      return;
    }
    showAlert(`Ошибка разбора CSV: ${err.message}`);
  }
}

async function importCsv() {
  if (!state.pendingCsv) return;
  try {
    $("importCsvBtn").disabled = true;
    const fd = new FormData();
    if (state.pendingCsv.file) {
      fd.append("file", state.pendingCsv.file);
      fd.append("save_to_library", "true");
    }
    if (state.pendingCsv.catalogFile) {
      fd.append("catalog_file", state.pendingCsv.catalogFile);
      fd.append("catalog_source", state.pendingCsv.catalogSource || "");
    }
    fd.append("include_needs_check", String($("chkIncludeNeedsCheck").checked));
    fd.append("skip_already_completed", String($("chkSkipCompleted").checked));
    const res = await api("/api/csv/import", { method: "POST", body: fd });
    $("csvPreviewBox").classList.add("hidden");
    showAlert(`Импорт «${res.filename}»: добавлено в очередь ${res.added}, пропущено дублей ${res.skipped}.`);
    resetTaskFiltersToAll();
    await loadWorkspaceCsvs();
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
  const activeDl = Number(q.active_downloads || 0);
  const parTag = activeDl > 0 ? ` · Загрузок: ${activeDl}` : "";
  $("queueSummary").textContent = `Всего: ${c.total || 0} · Очередь: ${c.queued || 0} · Готово: ${c.completed || 0} · Ошибок: ${c.failed || 0}${parTag}`;
  if (q.vpn_alert) showAlert(q.vpn_alert);
  else if (q.queue_alert) showAlert(q.queue_alert);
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
      } else if (msg.type === "queue_alert") {
        showAlert(msg.reason || "Площадка требует входа — остальные задачи продолжают работу.");
      } else if (msg.type === "components_install" || msg.type === "ffmpeg_install") {
        $("ffmpegLabel").textContent = msg.state.message || "Установка...";
        if (!msg.state.busy) {
          $("installAllBtn").disabled = false;
          loadSystemStatus();
        }
      } else if (msg.type === "auth_updated") {
        loadCredentials();
        if (currentAuthProvider === msg.provider && $("authMsg")) {
          $("authMsg").textContent = `✅ ${msg.message || "Вход выполнен и cookies сохранены!"}`;
          if ($("finishBrowserLoginBtn")) $("finishBrowserLoginBtn").classList.add("hidden");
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
  $("installAllBtn").addEventListener("click", installAllComponents);
  if ($("genTestDatasetBtn")) $("genTestDatasetBtn").addEventListener("click", generateLocalTestDataset);
  $("importAllPresetsBtn").addEventListener("click", importAllPresets);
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
  $("clearAllBtn").addEventListener("click", async () => {
    if (!confirm("Очистить всю очередь задач? Уже готовые файлы на дисках удалены не будут.")) return;
    const res = await api("/api/queue/clear-all", { method: "POST" });
    showAlert(`Очередь очищена (удалено задач: ${res.removed || 0}).`);
    await loadTasks();
  });
  $("uploadTorrentsBtn").addEventListener("click", () => $("torrentFilesInput").click());
  if ($("syncTorrentsBtn")) {
    $("syncTorrentsBtn").addEventListener("click", syncSavedTorrents);
  }
  $("torrentFilesInput").addEventListener("change", async () => {
    const files = $("torrentFilesInput").files;
    if (!files || !files.length) return;
    await uploadTorrentFiles(files);
    $("torrentFilesInput").value = "";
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
    if (fi.files && fi.files.length) {
      handleDroppedOrPickedFiles(fi.files);
      fi.value = "";
    }
  });
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer.files && e.dataTransfer.files.length) {
      handleDroppedOrPickedFiles(e.dataTransfer.files);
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
