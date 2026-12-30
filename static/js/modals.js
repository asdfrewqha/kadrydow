"use strict";

import { $ } from "./api.js";

const openStack = [];
const closeCallbacks = new Map();
let lastFocusedEl = null;

export function openModal(id, onClose = null) {
  const el = $(id);
  if (!el) return;
  if (!openStack.length) {
    lastFocusedEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  el.classList.remove("hidden");
  const idx = openStack.indexOf(id);
  if (idx >= 0) openStack.splice(idx, 1);
  openStack.push(id);
  if (onClose) closeCallbacks.set(id, onClose);
  document.body.classList.add("modal-open");
}

export function closeModal(id) {
  const el = $(id);
  if (!el) return;
  el.classList.add("hidden");
  const idx = openStack.indexOf(id);
  if (idx >= 0) openStack.splice(idx, 1);
  const cb = closeCallbacks.get(id);
  closeCallbacks.delete(id);
  if (cb) cb();
  if (!openStack.length) {
    document.body.classList.remove("modal-open");
    if (lastFocusedEl && typeof lastFocusedEl.focus === "function") {
      try {
        lastFocusedEl.focus();
      } catch {
        // ignore detached node
      }
    }
    lastFocusedEl = null;
  }
}

export function initModalHandlers() {
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && openStack.length) {
      e.preventDefault();
      closeModal(openStack[openStack.length - 1]);
    }
  });

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop && backdrop.id) {
        closeModal(backdrop.id);
      }
    });
  });
}

export function confirmDialog({
  title = "Подтверждение",
  message = "Вы уверены?",
  confirmLabel = "Подтвердить",
  cancelLabel = "Отмена",
  danger = false,
} = {}) {
  return new Promise((resolve) => {
    $("confirmModalTitle").textContent = title;
    $("confirmModalMessage").textContent = message;
    const okBtn = $("confirmOkBtn");
    const cancelBtn = $("confirmCancelBtn");
    const closeBtn = $("closeConfirmModal");
    okBtn.textContent = confirmLabel;
    cancelBtn.textContent = cancelLabel;
    okBtn.className = danger ? "btn btn-danger-solid" : "btn btn-primary";

    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      closeBtn.removeEventListener("click", onCancel);
      closeModal("confirmModal");
      resolve(val);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);

    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
    closeBtn.addEventListener("click", onCancel);

    openModal("confirmModal", () => {
      if (!settled) {
        settled = true;
        okBtn.removeEventListener("click", onOk);
        cancelBtn.removeEventListener("click", onCancel);
        closeBtn.removeEventListener("click", onCancel);
        resolve(false);
      }
    });
    okBtn.focus();
  });
}
