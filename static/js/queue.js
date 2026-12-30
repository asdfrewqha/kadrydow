"use strict";

import { $, api, debounce, escapeHtml } from "./api.js";
import { closeModal, confirmDialog, openModal } from "./modals.js";
import { ACTIVE_STAGES, STAGE_LABELS, state } from "./state.js";
import { hideGlobalAlert, showGlobalAlert, showToast } from "./toast.js";

function progressBarHtml(pct, activeStage, targetStage, isErr) {
  const num = Number(pct || 0);
  const cls = num >= 100 ? "done" : isErr ? "err" : "";
  const show = num > 0 || activeStage === targetStage;
  return `
    <div class="progress-wrap"><div class="progress-bar ${cls}" style="width:${Math.min(100, Math.max(0, num))}%"></div></div>
    <div class="progress-lbl">${show ? `${Math.round(num)}%` : "—"}</div>
  `;
}

function buildTaskRowInnerHtml(t) {
  const [lbl, cls] = STAGE_LABELS[t.stage] || [t.stage, ""];
  const badges = [];
  if (t.season && t.episode) {
    badges.push(`<span class="tag info">S${String(t.season).padStart(2, "0")}E${String(t.episode).padStart(2, "0")}</span>`);
  } else if (t.is_series) {
    badges.push(`<span class="tag info">Сериал</span>`);
  }
  if (t.was_hdr) badges.push(`<span class="tag warn">HDR→SDR</span>`);
  if (t.source_deleted) badges.push(`<span class="tag ok">Д1 очищен</span>`);

  const checked = state.selectedIds.has(t.id) ? "checked" : "";
  const isActive = ACTIVE_STAGES.has(t.stage);
  const srcLink =
    t.source_url && /^https?:\/\//i.test(t.source_url)
      ? `<a class="inline-ext-link" href="${escapeHtml(t.source_url)}" target="_blank" rel="noopener" title="Открыть источник">↗</a>`
      : "";
  const canRetry = t.stage === "failed" || t.stage === "paused" || t.stage === "skipped";
  const canSkip = t.stage === "queued";

  return `
    <td class="col-check">
      <input type="checkbox" class="row-check" data-check-id="${t.id}" ${checked} aria-label="Выбрать ${escapeHtml(t.item_id)}" />
    </td>
    <td>
      <div class="cell-id"><strong>${escapeHtml(t.item_id)}</strong>${srcLink}</div>
      <div class="muted-inline">${escapeHtml(t.provider)}</div>
    </td>
    <td>
      <div class="cell-title">${escapeHtml(t.title)} ${t.year ? `<span class="muted-inline">(${t.year})</span>` : ""} ${badges.join(" ")}</div>
      <div class="cell-msg ${t.error ? "text-err" : ""}">${escapeHtml(t.error || t.message || "")}</div>
    </td>
    <td>${progressBarHtml(t.download_progress, t.stage, "downloading", t.stage === "failed" && t.download_progress < 100)}</td>
    <td>${progressBarHtml(t.transcode_progress, t.stage, "transcoding", t.stage === "failed" && t.download_progress >= 100 && t.transcode_progress < 100)}</td>
    <td>${progressBarHtml(t.stills_progress, t.stage, "extracting", t.stage === "failed" && t.transcode_progress >= 100 && t.stills_progress < 100)}</td>
    <td><span class="tag ${cls}">${escapeHtml(lbl)}</span></td>
    <td>
      <div class="row-actions">
        <button class="btn-mini" type="button" data-logs="${t.id}" title="Журнал задачи">Лог</button>
        ${canSkip ? `<button class="btn-mini" type="button" data-skip="${t.id}" title="Пропустить">⏭</button>` : ""}
        ${canRetry ? `<button class="btn-mini" type="button" data-retry="${t.id}" title="Повторить">↻</button>` : ""}
        ${!isActive ? `<button class="btn-mini" type="button" data-del="${t.id}" title="Удалить">✕</button>` : ""}
      </div>
    </td>
  `;
}

function matchesCurrentFilter(t) {
  if (state.stageFilter !== "all") {
    const allowed = state.stageFilter.split(",").map((s) => s.trim()).filter(Boolean);
    if (allowed.length && !allowed.includes(t.stage)) return false;
  }
  if (state.providerFilter !== "all" && t.provider !== state.providerFilter) {
    return false;
  }
  const q = state.search.trim().toLowerCase();
  if (q) {
    const hay = `${t.item_id} ${t.certificate_number} ${t.title} ${t.original_title || ""}`.toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}

export function renderPipelineStrip() {
  const c = state.counts || {};
  const total = Number(c.total || 0);
  const queued = Number(c.queued || 0);
  const downloading = Number(c.downloading || 0);
  const transcoding = Number(c.downloaded || 0) + Number(c.transcoding || 0);
  const stills = Number(c.transcoded || 0) + Number(c.extracting || 0) + Number(c.cleaning || 0);
  const completed = Number(c.completed || 0);
  const skipped = Number(c.skipped || 0);
  const failed = Number(c.failed || 0) + Number(c.paused || 0);

  const doneCount = completed + skipped;
  const overallPct = total > 0 ? Math.round((doneCount / total) * 100) : 0;

  const setNum = (id, val) => {
    const el = $(id);
    if (el) el.textContent = String(val);
  };
  setNum("pipeQueuedCount", queued);
  setNum("pipeDownloadCount", downloading);
  setNum("pipeTranscodeCount", transcoding);
  setNum("pipeStillsCount", stills);
  setNum("pipeDoneCount", completed);
  setNum("pipeFailedCount", failed);

  $("pipeOverallFill").style.width = `${overallPct}%`;
  $("pipeOverallLabel").textContent =
    total > 0 ? `Готово ${doneCount} из ${total} (${overallPct}%)` : "Очередь пуста";

  // Highlight active tab counts
  const tabCounts = {
    all: total,
    queued,
    downloading,
    "downloaded,transcoding": transcoding,
    "transcoded,extracting,cleaning": stills,
    completed,
    skipped,
    failed,
  };
  $("stageTabs").querySelectorAll(".tab").forEach((tab) => {
    const key = tab.dataset.stage;
    const countSpan = tab.querySelector(".tab-count");
    if (countSpan) countSpan.textContent = String(tabCounts[key] ?? 0);
    tab.classList.toggle("active", key === state.stageFilter);
  });

  document.querySelectorAll(".pipe-step[data-pipe-stage]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.pipeStage === state.stageFilter);
  });
}

function updateBulkBar() {
  const count = state.selectedIds.size;
  $("bulkBar").classList.toggle("hidden", count === 0);
  $("bulkSelectedCount").textContent = String(count);

  const selectAll = $("selectAllTasks");
  if (!selectAll) return;
  if (!state.tasks.length) {
    selectAll.checked = false;
    selectAll.indeterminate = false;
    return;
  }
  const selectedVisible = state.tasks.filter((t) => state.selectedIds.has(t.id)).length;
  selectAll.checked = selectedVisible > 0 && selectedVisible === state.tasks.length;
  selectAll.indeterminate = selectedVisible > 0 && selectedVisible < state.tasks.length;
}

export function renderTasks() {
  const tbody = $("tasksBody");
  if (!state.tasks.length) {
    tbody.innerHTML = "";
    $("emptyQueueState").classList.remove("hidden");
    updateBulkBar();
    return;
  }
  $("emptyQueueState").classList.add("hidden");
  tbody.innerHTML = state.tasks
    .map((t) => `<tr data-task-id="${t.id}" class="${state.selectedIds.has(t.id) ? "row-selected" : ""}">${buildTaskRowInnerHtml(t)}</tr>`)
    .join("");
  updateBulkBar();
}

export function patchOrRefreshTask(task) {
  const idx = state.tasks.findIndex((x) => x.id === task.id);
  const fits = matchesCurrentFilter(task);

  if (idx >= 0 && fits) {
    state.tasks[idx] = task;
    const row = $("tasksBody").querySelector(`tr[data-task-id="${task.id}"]`);
    if (row) {
      row.innerHTML = buildTaskRowInnerHtml(task);
      row.classList.toggle("row-selected", state.selectedIds.has(task.id));
    } else {
      renderTasks();
    }
    updateBulkBar();
    return;
  }
  // Task entered or left current filter window -> reload cleanly
  loadTasks();
}

export function updateQueueState(q) {
  if (!q) return;
  state.queue = q;
  state.queueRunning = !!q.running;
  state.counts = q.counts || state.counts;
  $("startQueueBtn").classList.toggle("hidden", state.queueRunning);
  $("pauseQueueBtn").classList.toggle("hidden", !state.queueRunning);

  const c = state.counts || {};
  const activeDl = Number(q.active_downloads || 0);
  const parTag = activeDl > 0 ? ` · Загрузок: ${activeDl}` : "";
  const shown = state.tasks.length;
  const filtTotal = state.filteredTotal || shown;
  const filterInfo = state.stageFilter !== "all" || state.providerFilter !== "all" || state.search.trim()
    ? ` · Показано: ${shown}/${filtTotal}`
    : "";
  $("queueSummary").textContent =
    `Всего: ${c.total || 0} · Очередь: ${c.queued || 0} · Готово: ${c.completed || 0} · Ошибок: ${c.failed || 0}${parTag}${filterInfo}`;

  renderPipelineStrip();

  if (q.vpn_alert) showGlobalAlert(q.vpn_alert, "err");
  else if (q.queue_alert) showGlobalAlert(q.queue_alert, "warn");
}

export function resetTaskFiltersToAll() {
  state.stageFilter = "all";
  state.providerFilter = "all";
  state.search = "";
  $("searchInput").value = "";
  $("providerFilterSelect").value = "all";
  $("clearSearchBtn").classList.add("hidden");
  renderPipelineStrip();
}

export async function loadTasks() {
  const q = new URLSearchParams({
    stage: state.stageFilter,
    provider: state.providerFilter,
    search: state.search,
    limit: "500",
  });
  const data = await api(`/api/tasks?${q.toString()}`);
  state.tasks = data.tasks || [];
  state.filteredTotal = Number(data.filtered_total ?? state.tasks.length);
  state.counts = data.counts || {};

  // Drop selected IDs that no longer exist in current result when queue shrinks
  const validIds = new Set(state.tasks.map((t) => t.id));
  for (const id of Array.from(state.selectedIds)) {
    if (!validIds.has(id)) state.selectedIds.delete(id);
  }

  updateQueueState(data.queue);
  renderTasks();
}

async function runBulkAction(action) {
  const ids = Array.from(state.selectedIds);
  if (!ids.length) return;
  if (action === "delete") {
    const ok = await confirmDialog({
      title: "Удалить выбранные задачи",
      message: `Удалить из очереди выбранные задачи (${ids.length} шт.)? Активные загрузки и готовые файлы на дисках не пострадают.`,
      confirmLabel: "Удалить",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    const res = await api("/api/tasks/bulk", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task_ids: ids, action }),
    });
    state.selectedIds.clear();
    const labelMap = { retry: "Возвращено в очередь", skip: "Пропущено", delete: "Удалено" };
    showToast(`${labelMap[action] || "Готово"}: ${res.affected} шт.`, "ok", 3500);
    await loadTasks();
  } catch (err) {
    showToast(`Ошибка массового действия: ${err.message}`, "err", 5500);
  }
}

function renderLogsContent(task, logs) {
  $("logsModalTitle").textContent = `Лог: ${task.item_id} — ${task.title}`;
  const container = $("logsContent");
  if (!logs.length && !task.error) {
    container.innerHTML = `<div class="log-line log-info">Записей пока нет.</div>`;
    return;
  }
  const lines = logs.map((l) => {
    const lvl = String(l.level || "INFO").toUpperCase();
    const cls = lvl === "ERROR" ? "err" : lvl === "WARN" || lvl === "WARNING" ? "warn" : "info";
    return `<div class="log-line log-${cls}"><span class="log-ts">[${escapeHtml(l.created_at)}]</span> <span class="log-lvl">[${escapeHtml(lvl)}]</span> ${escapeHtml(l.message)}</div>`;
  });
  if (task.error) {
    lines.push(`<div class="log-line log-last-err">ПОСЛЕДНЯЯ ОШИБКА: ${escapeHtml(task.error)}</div>`);
  }
  container.innerHTML = lines.join("");
  container.scrollTop = container.scrollHeight;
}

async function fetchAndRenderLogs(taskId) {
  const data = await api(`/api/tasks/${taskId}/logs`);
  renderLogsContent(data.task, data.logs || []);
}

export async function openLogs(taskId) {
  state.activeLogsTaskId = taskId;
  await fetchAndRenderLogs(taskId);
  openModal("logsModal", () => {
    state.activeLogsTaskId = null;
    if (state.logsTimer) {
      clearInterval(state.logsTimer);
      state.logsTimer = null;
    }
  });
  if (state.logsAutoRefresh && !state.logsTimer) {
    state.logsTimer = setInterval(() => {
      if (state.activeLogsTaskId) fetchAndRenderLogs(state.activeLogsTaskId).catch(() => {});
    }, 2000);
  }
}

function setStageFilter(stage) {
  state.stageFilter = stage;
  renderPipelineStrip();
  loadTasks();
}

export function bindQueueEvents() {
  $("startQueueBtn").addEventListener("click", async () => {
    hideGlobalAlert();
    try {
      await api("/api/queue/start", { method: "POST" });
      showToast("Очередь запущена.", "ok", 2500);
      await loadTasks();
    } catch (err) {
      showToast(`Не удалось запустить очередь: ${err.message}`, "err");
    }
  });
  $("pauseQueueBtn").addEventListener("click", async () => {
    try {
      await api("/api/queue/pause", { method: "POST" });
      showToast("Очередь поставлена на паузу.", "warn", 2800);
      await loadTasks();
    } catch (err) {
      showToast(err.message, "err");
    }
  });
  $("retryFailedBtn").addEventListener("click", async () => {
    const res = await api("/api/queue/retry-failed", { method: "POST" });
    showToast(`Возвращено из ошибок: ${res.retried || 0}`, "ok", 3000);
    await loadTasks();
  });
  $("clearDoneBtn").addEventListener("click", async () => {
    const res = await api("/api/queue/clear-completed", { method: "POST" });
    showToast(`Удалено готовых/пропущенных задач: ${res.removed || 0}`, "info", 3000);
    await loadTasks();
  });
  $("clearAllBtn").addEventListener("click", async () => {
    const ok = await confirmDialog({
      title: "Очистить всю очередь",
      message: "Очистить всю очередь задач? Уже готовые файлы на Дисках 1–3 удалены не будут.",
      confirmLabel: "Очистить всё",
      danger: true,
    });
    if (!ok) return;
    const res = await api("/api/queue/clear-all", { method: "POST" });
    state.selectedIds.clear();
    showToast(`Очередь очищена (удалено задач: ${res.removed || 0}).`, "ok", 4000);
    await loadTasks();
  });

  // Pipeline overview strip click-to-filter
  document.querySelectorAll(".pipe-step[data-pipe-stage]").forEach((btn) => {
    btn.addEventListener("click", () => setStageFilter(btn.dataset.pipeStage));
  });

  // Stage tabs
  $("stageTabs").addEventListener("click", (e) => {
    const tab = e.target.closest(".tab[data-stage]");
    if (tab) setStageFilter(tab.dataset.stage);
  });

  // Provider filter
  $("providerFilterSelect").addEventListener("change", () => {
    state.providerFilter = $("providerFilterSelect").value;
    loadTasks();
  });

  // Search with clear button
  const runSearch = debounce(() => {
    state.search = $("searchInput").value;
    loadTasks();
  }, 220);
  $("searchInput").addEventListener("input", () => {
    $("clearSearchBtn").classList.toggle("hidden", !$("searchInput").value);
    runSearch();
  });
  $("clearSearchBtn").addEventListener("click", () => {
    $("searchInput").value = "";
    $("clearSearchBtn").classList.add("hidden");
    state.search = "";
    loadTasks();
  });

  // Select all & bulk actions
  $("selectAllTasks").addEventListener("change", () => {
    const checked = $("selectAllTasks").checked;
    state.tasks.forEach((t) => {
      if (checked) state.selectedIds.add(t.id);
      else state.selectedIds.delete(t.id);
    });
    renderTasks();
  });
  $("bulkRetryBtn").addEventListener("click", () => runBulkAction("retry"));
  $("bulkSkipBtn").addEventListener("click", () => runBulkAction("skip"));
  $("bulkDeleteBtn").addEventListener("click", () => runBulkAction("delete"));
  $("bulkClearSelectionBtn").addEventListener("click", () => {
    state.selectedIds.clear();
    renderTasks();
  });

  // Delegated row events on tbody (zero per-render listener churn)
  $("tasksBody").addEventListener("click", async (e) => {
    const check = e.target.closest("[data-check-id]");
    if (check) {
      const id = Number(check.dataset.checkId);
      if (check.checked) state.selectedIds.add(id);
      else state.selectedIds.delete(id);
      const tr = check.closest("tr");
      if (tr) tr.classList.toggle("row-selected", check.checked);
      updateBulkBar();
      return;
    }
    const logsBtn = e.target.closest("[data-logs]");
    if (logsBtn) {
      await openLogs(Number(logsBtn.dataset.logs));
      return;
    }
    const skipBtn = e.target.closest("[data-skip]");
    if (skipBtn) {
      await api(`/api/tasks/${skipBtn.dataset.skip}/skip`, { method: "POST" });
      showToast("Задача пропущена.", "info", 2200);
      await loadTasks();
      return;
    }
    const retryBtn = e.target.closest("[data-retry]");
    if (retryBtn) {
      await api(`/api/tasks/${retryBtn.dataset.retry}/retry`, { method: "POST" });
      showToast("Задача возвращена в очередь.", "ok", 2200);
      await loadTasks();
      return;
    }
    const delBtn = e.target.closest("[data-del]");
    if (delBtn) {
      const id = Number(delBtn.dataset.del);
      await api(`/api/tasks/${id}`, { method: "DELETE" });
      state.selectedIds.delete(id);
      await loadTasks();
    }
  });

  // Logs modal controls
  $("closeLogsModal").addEventListener("click", () => closeModal("logsModal"));
  $("refreshLogsBtn").addEventListener("click", () => {
    if (state.activeLogsTaskId) fetchAndRenderLogs(state.activeLogsTaskId).catch(() => {});
  });
  $("copyLogsBtn").addEventListener("click", async () => {
    const text = $("logsContent").innerText || "";
    try {
      await navigator.clipboard.writeText(text);
      showToast("Лог скопирован в буфер обмена.", "ok", 2200);
    } catch {
      showToast("Не удалось скопировать лог.", "warn", 2500);
    }
  });
  $("chkLogsAutoRefresh").addEventListener("change", () => {
    state.logsAutoRefresh = $("chkLogsAutoRefresh").checked;
    if (state.logsTimer) {
      clearInterval(state.logsTimer);
      state.logsTimer = null;
    }
    if (state.logsAutoRefresh && state.activeLogsTaskId) {
      state.logsTimer = setInterval(() => {
        if (state.activeLogsTaskId) fetchAndRenderLogs(state.activeLogsTaskId).catch(() => {});
      }, 2000);
    }
  });
}
