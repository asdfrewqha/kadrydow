"use strict";

import { $ } from "./api.js";

const ICONS = {
  info: "ℹ",
  ok: "✓",
  warn: "⚠",
  err: "✕",
};

export function showToast(message, type = "info", durationMs = 4500) {
  const container = $("toastContainer");
  if (!container) return;

  const toast = document.createElement("div");
  toast.className = `toast toast-${type}`;
  toast.setAttribute("role", type === "err" ? "alert" : "status");

  const icon = document.createElement("span");
  icon.className = "toast-icon";
  icon.textContent = ICONS[type] || ICONS.info;

  const text = document.createElement("span");
  text.className = "toast-text";
  text.textContent = String(message || "");

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close";
  closeBtn.setAttribute("aria-label", "Закрыть уведомление");
  closeBtn.textContent = "✕";

  let removed = false;
  const dismiss = () => {
    if (removed) return;
    removed = true;
    toast.classList.add("toast-out");
    setTimeout(() => toast.remove(), 180);
  };

  closeBtn.addEventListener("click", dismiss);
  toast.append(icon, text, closeBtn);
  container.appendChild(toast);

  if (durationMs > 0) {
    setTimeout(dismiss, durationMs);
  }
}

export function showGlobalAlert(msg, level = "warn") {
  const banner = $("globalAlert");
  const text = $("globalAlertText");
  if (!banner || !text) return;
  text.textContent = String(msg || "");
  banner.classList.remove("hidden", "alert-warn", "alert-err", "alert-info");
  banner.classList.add(`alert-${level}`);
}

export function hideGlobalAlert() {
  const banner = $("globalAlert");
  if (banner) banner.classList.add("hidden");
}
