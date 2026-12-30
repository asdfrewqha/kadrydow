"use strict";

import { $, api, escapeHtml } from "./api.js";
import { closeModal, confirmDialog, openModal } from "./modals.js";
import { state } from "./state.js";
import { showGlobalAlert, showToast } from "./toast.js";

let _onStatusRefresh = async () => {};

export function setSettingsHooks({ onStatusRefresh }) {
  if (onStatusRefresh) _onStatusRefresh = onStatusRefresh;
}

function clampInt(val, min, max, fallback) {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, Math.round(n)));
}

function clampFloat(val, min, max, fallback) {
  const n = Number(val);
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

function readFormPayload() {
  return {
    disk1_path: $("disk1Input").value.trim(),
    disk2_path: $("disk2Input").value.trim(),
    disk3_path: $("disk3Input").value.trim(),
    delete_source_after_processing: $("chkDeleteSource").checked,
    tonemap_hdr_to_sdr: $("chkTonemapHdr").checked,
    overwrite_existing: $("chkOverwrite").checked,
    stills_only_sharpest: $("chkOnlySharpest").checked,
    stills_contact_sheets: $("chkContactSheets").checked,
    vpn_require_active: $("chkVpnGuard").checked,
    parallel_downloads: clampInt($("parallelDownloadsInput").value, 1, 8, 2),
    download_timeout_seconds: clampInt($("dlTimeoutMinInput").value, 1, 480, 30) * 60,
    stall_timeout_seconds: clampInt($("stallTimeoutMinInput").value, 1, 60, 3) * 60,
    processing_timeout_seconds: clampInt($("procTimeoutMinInput").value, 1, 480, 45) * 60,
    video_crf: clampInt($("videoCrfInput").value, 18, 40, 28),
    chunk_seconds: clampInt($("chunkSecondsInput").value, 30, 600, 300),
    scene_threshold: clampFloat($("sceneThresholdInput").value, 0.06, 0.94, 0.3),
    stills_max_width: clampInt($("stillsMaxWidthInput").value, 0, 7680, 1920),
    max_retries: clampInt($("maxRetriesInput").value, 0, 10, 3),
    prefer_sdr: $("chkPreferSdr").checked,
    auto_expand_series: $("chkAutoExpandSeries").checked,
  };
}

function applySettingsToForm(s) {
  $("disk1Input").value = s.disk1_path || "";
  $("disk2Input").value = s.disk2_path || "";
  $("disk3Input").value = s.disk3_path || "";
  $("chkDeleteSource").checked = !!s.delete_source_after_processing;
  $("chkTonemapHdr").checked = !!s.tonemap_hdr_to_sdr;
  $("chkOverwrite").checked = !!s.overwrite_existing;
  $("chkOnlySharpest").checked = !!s.stills_only_sharpest;
  $("chkContactSheets").checked = !!s.stills_contact_sheets;
  $("chkVpnGuard").checked = !!s.vpn_require_active;
  $("parallelDownloadsInput").value = String(s.parallel_downloads ?? 2);
  $("dlTimeoutMinInput").value = String(Math.max(1, Math.round((s.download_timeout_seconds ?? 1800) / 60)));
  $("stallTimeoutMinInput").value = String(Math.max(1, Math.round((s.stall_timeout_seconds ?? 180) / 60)));
  $("procTimeoutMinInput").value = String(Math.max(1, Math.round((s.processing_timeout_seconds ?? 2700) / 60)));
  $("videoCrfInput").value = String(s.video_crf ?? 28);
  $("chunkSecondsInput").value = String(s.chunk_seconds ?? 300);
  $("sceneThresholdInput").value = String(s.scene_threshold ?? 0.3);
  $("stillsMaxWidthInput").value = String(s.stills_max_width ?? 1920);
  $("maxRetriesInput").value = String(s.max_retries ?? 3);
  $("chkPreferSdr").checked = s.prefer_sdr !== false;
  $("chkAutoExpandSeries").checked = s.auto_expand_series !== false;
  updateDirtyIndicator();
  updateCollapsedSummary();
}

export function updateDirtyIndicator() {
  const dirty = state.savedSettingsJson !== "" && JSON.stringify(readFormPayload()) !== state.savedSettingsJson;
  $("settingsDirtyBadge").classList.toggle("hidden", !dirty);
  $("resetSettingsBtn").classList.toggle("hidden", !dirty);
}

export function updateCollapsedSummary() {
  const el = $("setupSummaryText");
  if (!el) return;
  const s = state.settings || {};
  const d1 = s.disk1_path ? shortPath(s.disk1_path) : "не задан";
  const d2 = s.disk2_path ? shortPath(s.disk2_path) : "не задан";
  const d3 = s.disk3_path ? shortPath(s.disk3_path) : "не задан";
  const par = s.parallel_downloads ?? 2;
  el.textContent = `Д1: ${d1} · Д2: ${d2} · Д3: ${d3} · Потоков: ${par}`;
}

function shortPath(p) {
  const norm = String(p || "").replace(/\\/g, "/").replace(/\/+$/, "");
  const parts = norm.split("/");
  if (parts.length <= 2) return norm;
  return `…/${parts.slice(-2).join("/")}`;
}

export function renderDiskMeta(key, info) {
  state.disksInfo[key] = info || null;
  const el = $(`${key}Meta`);
  if (!el) return;
  if (!info || !info.path) {
    el.innerHTML = `<span class="muted-inline">Путь не задан</span>`;
    return;
  }
  const free = Number(info.free_gb ?? 0);
  const total = Number(info.total_gb ?? 0);
  const usedPct = Math.max(0, Math.min(100, Number(info.used_percent ?? (total > 0 ? ((total - free) / total) * 100 : 0))));
  const exists = info.exists ? "✓ папка готова" : "будет создана";
  let meterCls = "ok";
  let warn = "";
  if (key === "disk1" && free < 5) {
    meterCls = "err";
    warn = " · ⚠ критически мало места";
  } else if (key === "disk1" && free < 15) {
    meterCls = "warn";
    warn = " · ⚠ мало места для крупных фильмов";
  } else if (usedPct > 90) {
    meterCls = "err";
  } else if (usedPct > 78) {
    meterCls = "warn";
  }
  el.innerHTML = `
    <div class="disk-meter-row">
      <div class="disk-meter" aria-label="Заполнено ${Math.round(usedPct)}%">
        <div class="disk-meter-fill ${meterCls}" style="width:${usedPct.toFixed(1)}%"></div>
      </div>
      <span class="disk-meter-text ${meterCls !== "ok" ? `text-${meterCls}` : ""}">
        Свободно <strong>${free} ГБ</strong> из ${total} ГБ (${exists})${escapeHtml(warn)}
      </span>
    </div>
  `;
}

export async function loadSettings() {
  const s = await api("/api/settings");
  state.settings = s;
  applySettingsToForm(s);
  state.savedSettingsJson = JSON.stringify(readFormPayload());
  updateDirtyIndicator();
}

export async function saveSettings() {
  const btn = $("saveSettingsBtn");
  try {
    btn.disabled = true;
    const payload = readFormPayload();
    const updated = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.settings = updated;
    applySettingsToForm(updated);
    state.savedSettingsJson = JSON.stringify(readFormPayload());
    updateDirtyIndicator();
    await _onStatusRefresh();
    await loadVpnStatus();
    showToast("Настройки дисков и кодирования сохранены.", "ok");
  } catch (err) {
    showToast(`Ошибка сохранения: ${err.message}`, "err", 6500);
  } finally {
    btn.disabled = false;
  }
}

export function resetUnsavedSettings() {
  applySettingsToForm(state.settings || {});
  showToast("Несохранённые изменения сброшены.", "info", 2800);
}

export async function loadVpnStatus() {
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
      showGlobalAlert(net.reason || "VPN не активен — стоп-кран очереди сработает при запуске.", "err");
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

export async function rememberHomeIp() {
  try {
    const res = await api("/api/network/remember-home-ip", { method: "POST" });
    showToast(`Домашний IP сохранён: ${res.home_ip}. Теперь включите VPN и нажмите «↻» в шапке.`, "ok", 6500);
    await loadVpnStatus();
  } catch (err) {
    showToast(err.message, "err");
  }
}

export async function flattenDisk3Dirs() {
  const ok = await confirmDialog({
    title: "Выровнять папки на Диске 3",
    message: "Перенести устаревшие подпапки chunk-* на Диске 3 в плоскую структуру {ПУ}/*.webp с catalog.json?",
    confirmLabel: "Выровнять",
  });
  if (!ok) return;
  const btn = $("flattenDisk3Btn");
  try {
    btn.disabled = true;
    const res = await api("/api/stills/flatten-disk3", { method: "POST" });
    const count = Number(res.flattened_dirs ?? res.processed ?? 0);
    showToast(`Диск 3 проверен: выровнено папок — ${count}.`, "ok", 5500);
  } catch (err) {
    showToast(`Ошибка выравнивания Диска 3: ${err.message}`, "err", 6500);
  } finally {
    btn.disabled = false;
  }
}

export async function openFolderPicker(diskKey) {
  state.activeDiskField = diskKey;
  $("folderModalTitle").textContent = `Выбор папки для ${diskKey.toUpperCase()}`;
  openModal("folderModal");
  const cur = $(`${diskKey}Input`).value.trim();
  await browseTo(cur || "");
}

export async function browseTo(pathStr) {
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

    const list = data.entries || [];
    $("folderList").innerHTML = list.length
      ? list
          .map(
            (e) =>
              `<button type="button" class="folder-item" data-path="${escapeHtml(e.path)}">📁 <span>${escapeHtml(e.name)}</span></button>`
          )
          .join("")
      : `<div class="muted pad-12">Нет вложенных папок</div>`;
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
    showToast(`Создана папка: ${res.name}`, "ok", 2500);
  } catch (err) {
    showToast(err.message, "err");
  }
}

export function bindSettingsEvents() {
  const formScope = $("settingsCard");
  if (formScope) {
    formScope.addEventListener("input", updateDirtyIndicator);
    formScope.addEventListener("change", updateDirtyIndicator);
  }

  $("saveSettingsBtn").addEventListener("click", saveSettings);
  $("resetSettingsBtn").addEventListener("click", resetUnsavedSettings);
  $("rememberHomeIpBtn").addEventListener("click", rememberHomeIp);
  $("refreshVpnBtn").addEventListener("click", loadVpnStatus);
  $("flattenDisk3Btn").addEventListener("click", flattenDisk3Dirs);

  document.querySelectorAll("[data-pick]").forEach((btn) =>
    btn.addEventListener("click", () => openFolderPicker(btn.dataset.pick))
  );

  $("rootsBar").addEventListener("click", (e) => {
    const b = e.target.closest("[data-root]");
    if (b) browseTo(b.dataset.root);
  });
  $("folderList").addEventListener("click", (e) => {
    const item = e.target.closest("[data-path]");
    if (item) browseTo(item.dataset.path);
  });

  $("closeFolderModal").addEventListener("click", () => closeModal("folderModal"));
  $("cancelFolderBtn").addEventListener("click", () => closeModal("folderModal"));
  $("folderUpBtn").addEventListener("click", () => browseTo($("folderUpBtn").dataset.parent || ""));
  $("createFolderBtn").addEventListener("click", createSubfolder);
  $("newFolderName").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      createSubfolder();
    }
  });
  $("selectFolderBtn").addEventListener("click", () => {
    if (state.activeDiskField && state.browsePath) {
      $(`${state.activeDiskField}Input`).value = state.browsePath;
      updateDirtyIndicator();
    }
    closeModal("folderModal");
  });
}
