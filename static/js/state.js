"use strict";

function readPref(key, fallback) {
  try {
    const val = localStorage.getItem(key);
    return val === null ? fallback : val;
  } catch {
    return fallback;
  }
}

export function writePref(key, value) {
  try {
    localStorage.setItem(key, String(value));
  } catch {
    // ignore storage errors
  }
}

export const state = {
  settings: {},
  savedSettingsJson: "",
  tasks: [],
  filteredTotal: 0,
  counts: {},
  queue: { running: false, active_downloads: 0, active_transcode_id: null, active_stills_id: null },
  queueRunning: false,
  stageFilter: "all",
  providerFilter: "all",
  search: "",
  selectedIds: new Set(),
  activeDiskField: null,
  browsePath: "",
  pendingCsv: null, // { file?: File, catalogFile?: string, catalogSource?: string }
  previewData: null,
  previewTab: "ready",
  currentAuthProvider: null,
  activeAuthTab: "browser",
  activeLogsTaskId: null,
  logsAutoRefresh: false,
  logsTimer: null,
  ws: null,
  wsConnected: false,
  wsRetryMs: 1000,
  setupCollapsed: readPref("kadro_setup_collapsed", "false") === "true",
  theme: readPref("kadro_theme", "dark"),
  isDocker: false,
  services: {},
  disksInfo: { disk1: null, disk2: null, disk3: null },
};

export const STAGE_LABELS = {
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

export const ACTIVE_STAGES = new Set(["downloading", "transcoding", "extracting", "cleaning"]);

export const PROVIDER_TITLES = {
  kinopub: "Kinopub (kino.watch)",
  rutracker: "RuTracker (Торренты)",
  kinogo: "Kinogo / Web / HLS",
  generic: "Прочие сайты (Cookies)",
  local: "Локальные файлы",
};
