"use strict";

import { $, api, escapeHtml } from "./api.js";
import { state } from "./state.js";
import { showToast } from "./toast.js";

let _onQueueChanged = async () => {};
let _onStatusRefresh = async () => {};
let _onResetFilters = () => {};

export function setCsvHooks({ onQueueChanged, onStatusRefresh, onResetFilters }) {
  if (onQueueChanged) _onQueueChanged = onQueueChanged;
  if (onStatusRefresh) _onStatusRefresh = onStatusRefresh;
  if (onResetFilters) _onResetFilters = onResetFilters;
}

function renderCatalogChips(containerId, items, isUser) {
  const el = $(containerId);
  if (!items.length) {
    el.innerHTML = `<div class="muted-inline">${isUser ? "Пока нет добавленных файлов — перетащите CSV слева." : "Нет стартовых CSV."}</div>`;
    return;
  }
  el.innerHTML = items
    .map(
      (f) => `
      <div class="csv-chip">
        <button type="button" class="csv-chip-main" data-cat-file="${escapeHtml(f.name)}" data-cat-src="${escapeHtml(f.source)}">
          <span class="csv-chip-name">📄 ${escapeHtml(f.name)}</span>
          <span class="csv-chip-size">${f.size_kb} КБ</span>
        </button>
        ${
          isUser
            ? `<button type="button" class="btn-mini btn-icon-mini" data-del-csv="${escapeHtml(f.name)}" title="Удалить из каталога">✕</button>`
            : ""
        }
      </div>`
    )
    .join("");
}

export async function loadWorkspaceCsvs() {
  const data = await api("/api/csv/catalog");
  renderCatalogChips("builtinCsvList", data.builtin || [], false);
  renderCatalogChips("userCsvList", data.user || [], true);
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

function renderPreviewSamples() {
  const data = state.previewData;
  const wrap = $("prevSamplesWrap");
  if (!data || !wrap) return;
  const tabMap = {
    ready: data.sample_ready || [],
    non_video: data.sample_non_video || [],
    skipped: data.sample_skipped || [],
    invalid: data.sample_invalid || [],
  };
  const rows = tabMap[state.previewTab] || [];

  $("prevSampleTabs").querySelectorAll("[data-prev-tab]").forEach((btn) => {
    const key = btn.dataset.prevTab;
    btn.classList.toggle("active", key === state.previewTab);
    const labelMap = {
      ready: `Готовые (${tabMap.ready.length})`,
      non_video: `Аудио (${tabMap.non_video.length})`,
      skipped: `Без ссылок (${tabMap.skipped.length})`,
      invalid: `Ошибки ПУ (${tabMap.invalid.length})`,
    };
    btn.textContent = labelMap[key] || key;
  });

  if (!rows.length) {
    wrap.innerHTML = `<div class="muted pad-12 text-center">В этой категории нет примеров строк.</div>`;
    return;
  }

  wrap.innerHTML = `
    <table class="mini-table">
      <thead>
        <tr>
          <th class="col-num">#</th>
          <th class="col-id">ПУ</th>
          <th>Название</th>
          <th class="col-prov">Площадка</th>
          <th>Статус / причина</th>
        </tr>
      </thead>
      <tbody>
        ${rows
          .map(
            (r) => `
          <tr>
            <td class="muted-inline">${r.row_number}</td>
            <td><strong>${escapeHtml(r.certificate_number || "—")}</strong></td>
            <td>${escapeHtml(r.title || "")}${r.year ? ` <span class="muted-inline">(${r.year})</span>` : ""}</td>
            <td><span class="tag">${escapeHtml(r.provider || "—")}</span></td>
            <td class="muted-inline">${escapeHtml(r.reason || r.status_raw || "")}${r.already_completed ? ' <span class="tag ok">уже готово</span>' : ""}</td>
          </tr>`
          )
          .join("")}
      </tbody>
    </table>
  `;
}

export async function previewCsv(source) {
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
    state.previewData = data;
    state.previewTab = (data.sample_ready || []).length ? "ready" : (data.sample_non_video || []).length ? "non_video" : "skipped";

    const c = data.counts || {};
    $("prevFileName").textContent = data.filename;
    $("prevSchemaTag").textContent = `схема: ${data.detected_schema} · ${data.encoding} · «${data.delimiter}»`;
    $("prevStats").innerHTML = [
      ["Всего строк", c.total, ""],
      ["Со ссылками", c.actionable, "ok"],
      ["Подтверждённые", c.ready_verified, "ok"],
      ["Проверить", c.ready_needs_check, "warn"],
      ["Уже готово", c.already_completed, "info"],
      ["Аудио без видео", c.skipped_non_video, "warn"],
      ["Без ссылок", c.skipped_no_source, ""],
    ]
      .map(
        ([lbl, val, cls]) =>
          `<div class="stat-item"><div class="stat-val ${cls ? `text-${cls}` : ""}">${val ?? 0}</div><div class="stat-lbl">${lbl}</div></div>`
      )
      .join("");
    renderPreviewSamples();
    $("csvPreviewBox").classList.remove("hidden");
  } catch (err) {
    if (source.file && String(err.message || "").toLowerCase().includes(".torrent")) {
      await uploadTorrentFiles([source.file]);
      return;
    }
    showToast(`Ошибка разбора CSV: ${err.message}`, "err", 6500);
  }
}

export async function importCsv() {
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
    showToast(`Импорт «${res.filename}»: добавлено ${res.added}, пропущено ${res.skipped}.`, "ok", 5500);
    _onResetFilters();
    await loadWorkspaceCsvs();
    await _onQueueChanged();
  } catch (err) {
    showToast(`Ошибка импорта: ${err.message}`, "err", 6500);
  } finally {
    $("importCsvBtn").disabled = false;
  }
}

export async function importAllPresets() {
  const btn = $("importAllPresetsBtn");
  try {
    btn.disabled = true;
    const fd = new FormData();
    fd.append("include_needs_check", String($("chkIncludeNeedsCheck").checked));
    fd.append("skip_already_completed", String($("chkSkipCompleted").checked));
    const res = await api("/api/csv/import-all-presets", { method: "POST", body: fd });
    showToast(
      `Рабочие списки (${(res.files || []).length} шт.): добавлено ${res.added}, пропущено ${res.skipped}.`,
      "ok",
      5500
    );
    _onResetFilters();
    await _onQueueChanged();
  } catch (err) {
    showToast(`Ошибка импорта стартовых CSV: ${err.message}`, "err", 6500);
  } finally {
    btn.disabled = false;
  }
}

export async function generateLocalTestDataset() {
  const btn = $("genTestDatasetBtn");
  try {
    btn.disabled = true;
    showToast("Генерирую 8 тестовых видеофайлов разных форматов на Диске 1...", "info", 4000);
    const res = await api("/api/test-dataset/generate?duration_sec=6", { method: "POST" });
    showToast(
      `Тестовый набор готов (${res.count} файлов, ${res.total_size_mb} МБ). Нажмите «Запустить очередь»!`,
      "ok",
      7000
    );
    _onResetFilters();
    await _onQueueChanged();
    await _onStatusRefresh();
  } catch (err) {
    showToast(`Ошибка генерации тестового набора: ${err.message}`, "err", 6500);
  } finally {
    btn.disabled = false;
  }
}

export async function uploadTorrentFiles(files) {
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  try {
    showToast("Загружаю и проверяю .torrent...", "info", 3000);
    const res = await api("/api/torrents/upload", { method: "POST", body: fd });
    const savedCount = (res.saved || []).length;
    if (!savedCount) {
      showToast("Файл не распознан как корректный .torrent.", "warn");
      return;
    }
    const parts = [`Загружено .torrent: ${savedCount}`];
    if (res.created) parts.push(`добавлено: ${res.created}`);
    if (res.requeued) parts.push(`повторено: ${res.requeued}`);
    if (res.already_queued) parts.push(`уже в очереди: ${res.already_queued}`);
    if (res.invalid) parts.push(`некорректных: ${res.invalid}`);
    showToast(`${parts.join(" · ")}${formatTorrentItemsSummary(res.items)}`, "ok", 6500);
    _onResetFilters();
    await _onQueueChanged();
    await _onStatusRefresh();
  } catch (err) {
    showToast(`Ошибка загрузки .torrent: ${err.message}`, "err", 6500);
  }
}

export async function syncSavedTorrents() {
  const btn = $("syncTorrentsBtn");
  try {
    if (btn) btn.disabled = true;
    const res = await api("/api/torrents/sync", { method: "POST" });
    showToast(
      `Проверено .torrent: ${res.scanned || 0} · Добавлено: ${res.created || 0} · Повторено: ${res.requeued || 0}${formatTorrentItemsSummary(res.items)}`,
      "ok",
      6000
    );
    _onResetFilters();
    await _onQueueChanged();
    await _onStatusRefresh();
  } catch (err) {
    showToast(`Ошибка синхронизации .torrent: ${err.message}`, "err", 6500);
  } finally {
    if (btn) btn.disabled = false;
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
  if (torrents.length) await uploadTorrentFiles(torrents);
  if (csvs.length) await previewCsv({ file: csvs[0] });
}

export function bindCsvEvents() {
  $("genTestDatasetBtn").addEventListener("click", generateLocalTestDataset);
  $("importAllPresetsBtn").addEventListener("click", importAllPresets);
  $("closePreviewBtn").addEventListener("click", () => $("csvPreviewBox").classList.add("hidden"));
  $("importCsvBtn").addEventListener("click", importCsv);

  $("prevSampleTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-prev-tab]");
    if (!btn) return;
    state.previewTab = btn.dataset.prevTab;
    renderPreviewSamples();
  });

  const handleCatalogClick = async (e) => {
    const delBtn = e.target.closest("[data-del-csv]");
    if (delBtn) {
      await api(`/api/csv/catalog/${encodeURIComponent(delBtn.dataset.delCsv)}`, { method: "DELETE" });
      showToast(`CSV «${delBtn.dataset.delCsv}» удалён.`, "info", 3000);
      await loadWorkspaceCsvs();
      return;
    }
    const openBtn = e.target.closest("[data-cat-file]");
    if (openBtn) {
      await previewCsv({ catalogFile: openBtn.dataset.catFile, catalogSource: openBtn.dataset.catSrc });
    }
  };
  $("builtinCsvList").addEventListener("click", handleCatalogClick);
  $("userCsvList").addEventListener("click", handleCatalogClick);

  $("uploadTorrentsBtn").addEventListener("click", () => $("torrentFilesInput").click());
  $("syncTorrentsBtn").addEventListener("click", syncSavedTorrents);
  $("torrentFilesInput").addEventListener("change", async () => {
    const files = $("torrentFilesInput").files;
    if (!files || !files.length) return;
    await uploadTorrentFiles(files);
    $("torrentFilesInput").value = "";
  });

  const dz = $("csvDropzone");
  const fi = $("csvFileInput");
  dz.addEventListener("click", () => fi.click());
  dz.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      fi.click();
    }
  });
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
}
