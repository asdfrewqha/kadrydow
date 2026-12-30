"use strict";

import { $, api, escapeHtml } from "./api.js";
import { closeModal, confirmDialog, openModal } from "./modals.js";
import { PROVIDER_TITLES, state } from "./state.js";
import { showToast } from "./toast.js";

const DEFAULT_LOGIN_URLS = {
  kinopub: "https://kino.watch/user/login",
  rutracker: "https://rutracker.org/forum/login.php",
  kinogo: "https://mov.kinogo1.biz/",
  generic: "https://",
};

export async function loadCredentials() {
  const data = await api("/api/credentials");
  const list = data.providers || [];
  $("providersList").innerHTML = list
    .map((p) => {
      const status = p.has_active_session
        ? `<span class="tag ok">Сессия активна</span>`
        : p.configured
          ? `<span class="tag warn">Нужен вход</span>`
          : `<span class="tag warn">Не настроен</span>`;
      const parts = [];
      if (p.has_api_token) parts.push("API-токен");
      if (p.has_username) parts.push(`логин: ${escapeHtml(p.username)}`);
      if (p.has_cookies) parts.push(`cookies: ${p.cookie_count}`);
      if (p.torznab_url) parts.push("Torznab");
      const sub = parts.length ? parts.join(" · ") : "Нет сохранённых данных входа";
      return `
        <div class="provider-card">
          <div class="provider-main">
            <div class="provider-title">${escapeHtml(PROVIDER_TITLES[p.provider] || p.provider)} ${status}</div>
            <div class="provider-sub">${sub}</div>
          </div>
          <div class="provider-actions">
            ${
              p.login_url
                ? `<a class="btn btn-secondary btn-sm" href="${escapeHtml(p.login_url)}" target="_blank" rel="noopener">Сайт ↗</a>`
                : ""
            }
            <button class="btn btn-primary btn-sm" type="button" data-auth="${escapeHtml(p.provider)}">Настроить</button>
          </div>
        </div>
      `;
    })
    .join("");
}

function setAuthTab(tabName) {
  state.activeAuthTab = tabName;
  const body = $("authModalBody");
  body.querySelectorAll("[data-auth-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.authTab === tabName);
  });
  body.querySelectorAll("[data-auth-panel]").forEach((panel) => {
    panel.classList.toggle("hidden", panel.dataset.authPanel !== tabName);
  });
}

function setAuthMsg(text, kind = "info") {
  const el = $("authMsg");
  if (!el) return;
  el.textContent = text;
  el.className = `auth-msg auth-msg-${kind}`;
  el.classList.toggle("hidden", !text);
}

export function openAuthModal(provider) {
  state.currentAuthProvider = provider;
  const defaultTab = state.isDocker && provider !== "kinopub" ? "cookies" : "browser";
  state.activeAuthTab = defaultTab;
  const defUrl = DEFAULT_LOGIN_URLS[provider] || "";
  $("authModalTitle").textContent = `Вход: ${PROVIDER_TITLES[provider] || provider}`;
  const body = $("authModalBody");

  const dockerNotice = state.isDocker
    ? `<div class="auth-msg auth-msg-warn">🐳 Docker-режим (без графического окна браузера). Используйте ${
        provider === "kinopub"
          ? "код привязки OAuth ниже"
          : provider === "rutracker"
            ? "вкладку «Cookies и API» или перетащите <code>.torrent</code> файлы напрямую без входа"
            : "вкладку «Cookies и API» (загрузите <code>cookies.txt</code> / JSON) или вход по логину и паролю"
      }.</div>`
    : "";

  const deviceSection =
    provider === "kinopub"
      ? `
      <div class="auth-section">
        <h4>📱 Быстрая привязка устройства Kinopub (OAuth API)</h4>
        <p class="muted">Самый надёжный способ: получите код и подтвердите его в кабинете.</p>
        <div id="kpDeviceArea"></div>
        <div class="btn-row">
          <button class="btn btn-primary btn-sm" id="kpGetCodeBtn" type="button">Получить код</button>
          <button class="btn btn-secondary btn-sm hidden" id="kpPollBtn" type="button">Я подтвердил — проверить</button>
        </div>
      </div>`
      : "";

  const rtApiSection =
    provider === "rutracker"
      ? `
      <div class="auth-section">
        <h4>🔌 Torznab API (Jackett / Prowlarr)</h4>
        <p class="muted">
          Можно подключить свой индексер Jackett/Prowlarr — или использовать <code>magnet:</code> ссылки / файлы <code>.torrent</code>.
        </p>
        <div class="stack-8">
          <input type="text" id="rtTorznabUrl" placeholder="Torznab URL (http://127.0.0.1:9117/api/v2.0/...)" />
          <input type="text" id="rtTorznabKey" placeholder="Torznab API Key" />
          <div><button class="btn btn-secondary btn-sm" id="saveRtApiBtn" type="button">Сохранить Torznab API</button></div>
        </div>
      </div>`
      : "";

  body.innerHTML = `
    <div id="authMsg" class="auth-msg hidden"></div>

    <div class="modal-tabs" role="tablist">
      <button type="button" class="tab active" data-auth-tab="browser" role="tab">${
        state.isDocker && provider === "kinopub" ? "📱 Код Kinopub" : "🌐 Окно браузера"
      }</button>
      <button type="button" class="tab" data-auth-tab="password" role="tab">🔑 Логин и пароль</button>
      <button type="button" class="tab" data-auth-tab="cookies" role="tab">📂 Cookies и API</button>
    </div>

    <div data-auth-panel="browser">
      ${dockerNotice}
      ${
        state.isDocker && provider === "kinopub"
          ? ""
          : `<div class="auth-section auth-section-accent">
        <h4>Отдельное окно браузера (Рекомендуется)</h4>
        <p class="muted">
          <strong>Закрывать основной Chrome не нужно!</strong> Откроется отдельное окно — войдите в аккаунт
          (и при необходимости пройдите капчу), cookies сохранятся автоматически.
        </p>
        <div class="stack-8">
          <input type="text" id="authLoginUrl" value="${escapeHtml(defUrl)}" placeholder="Адрес страницы входа (https://...)" />
          <div class="btn-row">
            <button class="btn btn-primary" id="openBrowserLoginBtn" type="button">🌐 1. Открыть окно входа</button>
            <button class="btn btn-secondary hidden" id="finishBrowserLoginBtn" type="button">✅ 2. Я вошёл — сохранить Cookies</button>
          </div>
        </div>
      </div>`
      }
      ${deviceSection}
    </div>

    <div data-auth-panel="password" class="hidden">
      <div class="auth-section">
        <h4>Прямой вход по логину и паролю</h4>
        <p class="muted">Программа отправит форму входа напрямую и проверит активную сессию.</p>
        <div class="stack-8">
          <input type="text" id="credUser" placeholder="Логин / Email" autocomplete="username" />
          <input type="password" id="credPass" placeholder="Пароль" autocomplete="current-password" />
          <div><button class="btn btn-primary" id="directLoginBtn" type="button">Войти и проверить</button></div>
        </div>
      </div>
    </div>

    <div data-auth-panel="cookies" class="hidden">
      ${rtApiSection}
      <div class="auth-section">
        <h4>Загрузить cookies.txt / JSON или API-токен</h4>
        <div class="stack-8">
          <div class="btn-row">
            <input type="file" id="cookiesFileInput" accept=".txt,.json" hidden />
            <button class="btn btn-secondary btn-sm" id="pickCookiesFileBtn" type="button">📂 Файл cookies.txt / JSON</button>
            <select id="browserSelect" class="select-auto">
              <option value="firefox">Из Firefox</option>
              <option value="chrome">Из Chrome (закр.)</option>
              <option value="edge">Из Edge (закр.)</option>
              <option value="safari">Из Safari (macOS)</option>
            </select>
            <button class="btn btn-secondary btn-sm" id="grabCookiesBtn" type="button">Подхватить</button>
          </div>
          <input type="text" id="credToken" placeholder="API-токен (если есть)" />
          <textarea id="credCookies" rows="4" placeholder="Или вставьте содержимое cookies.txt / JSON / Cookie: ..."></textarea>
        </div>
        <div class="modal-split-footer">
          <button class="btn btn-danger btn-sm" id="deleteCredBtn" type="button">Удалить данные</button>
          <button class="btn btn-primary btn-sm" id="saveCredBtn" type="button">Сохранить вручную</button>
        </div>
      </div>
    </div>
  `;

  body.querySelectorAll("[data-auth-tab]").forEach((btn) => {
    btn.addEventListener("click", () => setAuthTab(btn.dataset.authTab));
  });
  setAuthTab(defaultTab);

  openModal("authModal", () => {
    state.currentAuthProvider = null;
  });

  if ($("openBrowserLoginBtn")) {
    $("openBrowserLoginBtn").addEventListener("click", async () => {
      try {
        $("openBrowserLoginBtn").disabled = true;
        setAuthMsg("Открываю отдельное окно браузера для входа...", "info");
        const loginUrl = ($("authLoginUrl") ? $("authLoginUrl").value.trim() : defUrl);
        const res = await api(`/api/credentials/${provider}/browser-login/start`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ login_url: loginUrl }),
        });
        $("finishBrowserLoginBtn").classList.remove("hidden");
        setAuthMsg(
          `Окно (${res.browser}) открыто! Войдите в аккаунт — cookies подхватятся автоматически, либо нажмите «2. Я вошёл».`,
          "ok"
        );
      } catch (err) {
        setAuthMsg(`Ошибка: ${err.message}`, "err");
      } finally {
        $("openBrowserLoginBtn").disabled = false;
      }
    });
  }

  if ($("finishBrowserLoginBtn")) {
    $("finishBrowserLoginBtn").addEventListener("click", async () => {
      try {
        $("finishBrowserLoginBtn").disabled = true;
        setAuthMsg("Считываю cookies из окна браузера...", "info");
        const loginUrl = ($("authLoginUrl") ? $("authLoginUrl").value.trim() : defUrl);
        const res = await api(`/api/credentials/${provider}/browser-login/finish`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ login_url: loginUrl }),
        });
        setAuthMsg(`✅ ${res.message}`, "ok");
        $("finishBrowserLoginBtn").classList.add("hidden");
        showToast(res.message, "ok");
        await loadCredentials();
      } catch (err) {
        setAuthMsg(`Ошибка: ${err.message}`, "err");
      } finally {
        $("finishBrowserLoginBtn").disabled = false;
      }
    });
  }

  $("directLoginBtn").addEventListener("click", async () => {
    const username = $("credUser").value.trim();
    const password = $("credPass").value;
    if (!username || !password) {
      setAuthMsg("Введите логин и пароль.", "warn");
      return;
    }
    try {
      $("directLoginBtn").disabled = true;
      setAuthMsg("Выполняю вход и проверяю сессию...", "info");
      const loginUrl = ($("authLoginUrl") ? $("authLoginUrl").value.trim() : defUrl);
      const res = await api(`/api/credentials/${provider}/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username,
          password,
          login_url: loginUrl,
        }),
      });
      setAuthMsg(`✅ ${res.message}`, "ok");
      showToast(res.message, "ok");
      await loadCredentials();
    } catch (err) {
      setAuthMsg(`❌ ${err.message}`, "err");
    } finally {
      $("directLoginBtn").disabled = false;
    }
  });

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
        setAuthMsg(`✅ Файл «${file.name}» загружен и зашифрован!`, "ok");
        showToast(`Cookies из «${file.name}» сохранены.`, "ok");
        await loadCredentials();
      } catch (err) {
        setAuthMsg(`❌ ${err.message}`, "err");
      }
    };
    reader.readAsText(file);
  });

  if ($("kpGetCodeBtn")) {
    $("kpGetCodeBtn").addEventListener("click", async () => {
      try {
        setAuthMsg("Запрашиваю код у Kinopub...", "info");
        const res = await api("/api/credentials/kinopub/device-code", { method: "POST" });
        $("kpDeviceArea").innerHTML = `
          <div class="code-box">${escapeHtml(res.user_code)}</div>
          <div class="muted text-center">
            Подтвердите на <a href="${escapeHtml(res.verification_uri)}" target="_blank" rel="noopener" class="link-info">${escapeHtml(res.verification_uri)}</a>
          </div>
        `;
        $("kpPollBtn").classList.remove("hidden");
        setAuthMsg("Введите этот код в личном кабинете Kinopub.", "info");
      } catch (err) {
        setAuthMsg(`Ошибка: ${err.message}`, "err");
      }
    });
    $("kpPollBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/credentials/kinopub/device-poll", { method: "POST" });
        if (res.authorized) {
          setAuthMsg("✅ Успешно авторизовано!", "ok");
          showToast("Kinopub успешно авторизован.", "ok");
          await loadCredentials();
          setTimeout(() => closeModal("authModal"), 500);
        } else {
          setAuthMsg(`Ожидание подтверждения (${res.status})...`, "warn");
        }
      } catch (err) {
        setAuthMsg(`Ошибка: ${err.message}`, "err");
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
        setAuthMsg("✅ Настройки Torznab API сохранены!", "ok");
        showToast("Torznab API сохранён.", "ok");
        await loadCredentials();
      } catch (err) {
        setAuthMsg(`❌ ${err.message}`, "err");
      }
    });
  }

  $("grabCookiesBtn").addEventListener("click", async () => {
    try {
      const browser = $("browserSelect").value;
      setAuthMsg(`Читаю cookies из ${browser}...`, "info");
      const res = await api(`/api/credentials/${provider}/browser-cookies`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ browser }),
      });
      setAuthMsg(`✅ Сохранено cookies: ${res.count} шт.`, "ok");
      showToast(`Сохранено cookies: ${res.count} шт.`, "ok");
      await loadCredentials();
    } catch (err) {
      setAuthMsg(`❌ ${err.message}`, "err");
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
      setAuthMsg("✅ Сохранено в зашифрованное хранилище!", "ok");
      showToast("Данные входа сохранены.", "ok");
      await loadCredentials();
    } catch (err) {
      setAuthMsg(`❌ ${err.message}`, "err");
    }
  });

  $("deleteCredBtn").addEventListener("click", async () => {
    const ok = await confirmDialog({
      title: "Удалить данные площадки",
      message: `Удалить сохранённые логин, токены и cookies для «${PROVIDER_TITLES[provider] || provider}»?`,
      confirmLabel: "Удалить",
      danger: true,
    });
    if (!ok) return;
    await api(`/api/credentials/${provider}`, { method: "DELETE" });
    await loadCredentials();
    showToast("Данные площадки удалены.", "info");
    closeModal("authModal");
  });
}

export function onAuthUpdatedWs(msg) {
  loadCredentials();
  if (state.currentAuthProvider === msg.provider && $("authMsg")) {
    setAuthMsg(`✅ ${msg.message || "Вход выполнен и cookies сохранены!"}`, "ok");
    if ($("finishBrowserLoginBtn")) $("finishBrowserLoginBtn").classList.add("hidden");
  }
  showToast(msg.message || `Обновлена сессия: ${msg.provider}`, "ok");
}

export function bindAuthEvents() {
  $("providersList").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-auth]");
    if (btn) openAuthModal(btn.dataset.auth);
  });
  $("closeAuthModal").addEventListener("click", () => closeModal("authModal"));
}
