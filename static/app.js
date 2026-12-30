"use strict";

import { $, api } from "./js/api.js";
import { bindAuthEvents, loadCredentials, onAuthUpdatedWs } from "./js/auth.js";
import { bindCsvEvents, loadWorkspaceCsvs, setCsvHooks } from "./js/csv.js";
import { initModalHandlers } from "./js/modals.js";
import {
  bindQueueEvents,
  loadTasks,
  patchOrRefreshTask,
  resetTaskFiltersToAll,
  updateQueueState,
} from "./js/queue.js";
import {
  bindSettingsEvents,
  loadSettings,
  loadVpnStatus,
  renderDiskMeta,
  setSettingsHooks,
  updateCollapsedSummary,
} from "./js/settings.js";
import { state, writePref } from "./js/state.js";
import { hideGlobalAlert, showGlobalAlert, showToast } from "./js/toast.js";

function applyTheme(theme) {
  const next = theme === "light" ? "light" : "dark";
  state.theme = next;
  document.documentElement.setAttribute("data-theme", next);
  const btn = $("themeToggleBtn");
  if (btn) {
    btn.textContent = next === "light" ? "🌙" : "☀";
    btn.title = next === "light" ? "Включить тёмную тему" : "Включить светлую тему";
  }
  writePref("kadro_theme", next);
}

function applySetupCollapsed(collapsed) {
  state.setupCollapsed = !!collapsed;
  $("setupWorkspace").classList.toggle("hidden", state.setupCollapsed);
  $("setupCollapsedBar").classList.toggle("hidden", !state.setupCollapsed);
  const btn = $("toggleSetupBtn");
  if (btn) {
    btn.textContent = state.setupCollapsed ? "⚙ Настройка ▾" : "⚙ Настройка ▴";
    btn.setAttribute("aria-expanded", String(!state.setupCollapsed));
  }
  updateCollapsedSummary();
  writePref("kadro_setup_collapsed", state.setupCollapsed);
}

function updateWsBadge(connected) {
  state.wsConnected = !!connected;
  const dot = $("wsDot");
  const label = $("wsLabel");
  if (dot) dot.className = `dot ${connected ? "ok" : "warn"}`;
  if (label) label.textContent = connected ? "Live" : "Переподключение...";
}

async function loadSystemStatus() {
  try {
    const data = await api("/api/system/status");
    const gv = data.git_version || {};
    const restartWarn = data.restart_needed ? " · нужен перезапуск" : "";
    $("gitBadge").textContent = `${gv.tag || "dev"} · ${gv.branch || "?"} (${gv.commit || "?"})${restartWarn}`;
    if (data.restart_needed) {
      showGlobalAlert("На диске обнаружена новая версия кода. Перезапустите Start_* / docker compose.", "warn");
    }

    const torCount = Number(data.saved_torrents_count || 0);
    const syncBtn = $("syncTorrentsBtn");
    if (syncBtn) {
      syncBtn.classList.toggle("hidden", torCount <= 0);
      syncBtn.textContent = `📂 Из папки .torrent (${torCount})`;
    }

    const b = data.binaries || {};
    const svc = data.services || {};
    state.isDocker = !!data.is_docker;
    state.services = svc;
    const inst = data.components_install || data.ffmpeg_install || {};
    const allOk = !!b.all_ready;
    const isMulti = svc.mode === "multi";
    const multiAllOnline = isMulti
      ? !!(svc.bittorrent_rpc && svc.transcoder_online && svc.stills_online && b.ffmpeg_ok)
      : allOk;
    $("ffmpegDot").className = "dot " + (multiAllOnline ? "ok" : b.ffmpeg_ok ? "warn" : "err");

    const ffmpegPill = $("ffmpegPill");
    if (inst.busy) {
      $("ffmpegLabel").textContent = inst.message || "Установка компонентов...";
      $("installAllBtn").classList.add("hidden");
    } else if (isMulti) {
      const bt = svc.bittorrent_rpc ? "✓" : "✗";
      const ff = svc.transcoder_online ? "✓" : "…";
      const st = svc.stills_online ? "✓" : "…";
      $("ffmpegLabel").textContent = `Docker 4×: Web ✓ · BT ${bt} · FF ${ff} · Ст ${st}`;
      if (ffmpegPill) {
        ffmpegPill.title = `kadro-web: OK · kadro-bittorrent (aria2 RPC): ${bt} · kadro-transcoder: ${ff} · kadro-stills: ${st}`;
      }
      $("installAllBtn").classList.add("hidden");
    } else if (allOk) {
      const torLabel = b.aria2c_ok ? "aria2c ✓" : "libtorrent ✓";
      $("ffmpegLabel").textContent = `FFmpeg ✓ · ${torLabel}`;
      if (ffmpegPill) ffmpegPill.title = "Локальный однопроцессный режим (KADRO_ROLE=all)";
      $("installAllBtn").classList.add("hidden");
    } else {
      const missing = [];
      if (!b.ffmpeg_ok) missing.push("FFmpeg");
      if (!b.torrent_ready) missing.push("Торренты");
      $("ffmpegLabel").textContent = `Нужна установка: ${missing.join(" + ")}`;
      $("installAllBtn").classList.toggle("hidden", state.isDocker);
    }

    if (data.disks) {
      renderDiskMeta("disk1", data.disks.disk1);
      renderDiskMeta("disk2", data.disks.disk2);
      renderDiskMeta("disk3", data.disks.disk3);
    }

    $("vaultBadge").textContent =
      data.vault_backend === "keyring" ? "Keyring ОС ✓" : "Fernet ✓";

    updateQueueState(data.queue);
  } catch (err) {
    showToast(`Ошибка статуса системы: ${err.message}`, "err", 5000);
  }
}

async function installAllComponents() {
  const btn = $("installAllBtn");
  try {
    btn.disabled = true;
    $("ffmpegLabel").textContent = "Запускаю установку компонентов...";
    await api("/api/system/install-all", { method: "POST" });
    showToast("Установка компонентов запущена в фоне.", "info");
  } catch (err) {
    showToast(err.message, "err");
    btn.disabled = false;
  }
}

function connectWs() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  state.ws = ws;

  ws.onopen = () => {
    state.wsRetryMs = 1000;
    updateWsBadge(true);
  };

  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "queue_state") {
        updateQueueState(msg.state);
      } else if (msg.type === "task_updated" && msg.task) {
        patchOrRefreshTask(msg.task);
      } else if (msg.type === "vpn_alert") {
        showGlobalAlert(msg.reason || "VPN отключился — очередь остановлена.", "err");
        loadVpnStatus();
      } else if (msg.type === "queue_alert") {
        showGlobalAlert(msg.reason || "Площадка требует входа — остальные задачи продолжают работу.", "warn");
      } else if (msg.type === "components_install" || msg.type === "ffmpeg_install") {
        $("ffmpegLabel").textContent = msg.state.message || "Установка...";
        if (!msg.state.busy) {
          $("installAllBtn").disabled = false;
          loadSystemStatus();
          if (msg.state.error) showToast(`Ошибка установки: ${msg.state.error}`, "err", 6000);
          else showToast("Все компоненты установлены!", "ok");
        }
      } else if (msg.type === "auth_updated") {
        onAuthUpdatedWs(msg);
      }
    } catch {
      // ignore malformed messages
    }
  };

  ws.onclose = () => {
    updateWsBadge(false);
    const delay = state.wsRetryMs;
    state.wsRetryMs = Math.min(5000, state.wsRetryMs * 2);
    setTimeout(connectWs, delay);
  };
}

function bindGlobalEvents() {
  $("closeAlertBtn").addEventListener("click", hideGlobalAlert);
  $("installAllBtn").addEventListener("click", installAllComponents);
  $("themeToggleBtn").addEventListener("click", () => applyTheme(state.theme === "light" ? "dark" : "light"));
  $("toggleSetupBtn").addEventListener("click", () => applySetupCollapsed(!state.setupCollapsed));
  $("expandSetupBtn").addEventListener("click", () => applySetupCollapsed(false));

  setSettingsHooks({ onStatusRefresh: loadSystemStatus });
  setCsvHooks({
    onQueueChanged: loadTasks,
    onStatusRefresh: loadSystemStatus,
    onResetFilters: resetTaskFiltersToAll,
  });

  bindSettingsEvents();
  bindAuthEvents();
  bindCsvEvents();
  bindQueueEvents();
  initModalHandlers();
}

(async function init() {
  applyTheme(state.theme);
  applySetupCollapsed(state.setupCollapsed);
  updateWsBadge(false);
  bindGlobalEvents();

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
