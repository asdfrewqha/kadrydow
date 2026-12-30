"""Managed browser login window with CDP cookie capture (no need to close main Chrome!).

Launches the user's installed Chromium-based browser (Chrome / Edge / Brave / Chromium)
with a dedicated persistent profile directory and localhost DevTools port.
The user signs in normally (including any CAPTCHA/2FA if shown) and decrypted cookies
(including HttpOnly) are read directly from the live browser via Storage.getCookies.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional
from urllib.parse import urlparse

import httpx

from app.config import DATA_DIR, is_macos, is_windows
from app.security import PROVIDER_DOMAINS, PROVIDER_LOGIN_URLS, CredentialVault, cookies_netscape_to_dict

AUTH_COOKIE_MARKERS: dict[str, tuple[str, ...]] = {
    "rutracker": ("bb_session",),
    "kinopub": ("_identity", "_identity-frontend", "access_token"),
    "kinogo": ("dle_user_id", "dle_password"),
    "generic": (),
}

CaptureCallback = Callable[[str, int, dict[str, Any]], Coroutine[Any, Any, None]]


def find_chromium_browser() -> Optional[Path]:
    """Locate an installed Chrome, Edge, Brave, or Chromium executable across OSes."""
    candidates: list[Path] = []
    if is_windows():
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        candidates.extend(
            [
                Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
                Path(local) / "Chromium" / "Application" / "chrome.exe",
            ]
        )
    elif is_macos():
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            ]
        )
    else:
        for cmd in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "microsoft-edge",
            "brave-browser",
        ):
            found = shutil.which(cmd)
            if found:
                candidates.append(Path(found))

    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cdp_cookies_to_netscape(
    cdp_cookies: list[dict[str, Any]],
    domain_filters: tuple[str, ...] = (),
) -> tuple[str, int]:
    """Convert CDP Storage.getCookies array to Netscape cookies.txt format."""
    flts = tuple(f.lower().strip() for f in domain_filters if f and f.strip())
    lines = ["# Netscape HTTP Cookie File"]
    count = 0
    for c in cdp_cookies:
        domain = str(c.get("domain") or "")
        if not domain:
            continue
        if flts and not any(f in domain.lower() for f in flts):
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        raw_exp = c.get("expires")
        try:
            expires = int(float(raw_exp)) if raw_exp and float(raw_exp) > 0 else 0
        except (TypeError, ValueError):
            expires = 0
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        if name:
            lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
            count += 1
    return "\n".join(lines) + "\n", count


def _filters_for(provider: str, login_url: str = "", custom_domain: str = "") -> tuple[str, ...]:
    items = list(PROVIDER_DOMAINS.get(provider, ()))
    for url_or_dom in (custom_domain, login_url):
        val = (url_or_dom or "").strip()
        if not val:
            continue
        host = urlparse(val).netloc.lower() if "://" in val else val.lower()
        host = host.split(":")[0].lstrip(".")
        if host.startswith("www."):
            host = host[4:]
        # Take base domain if subdomain like mov.kinogo1.biz -> kinogo1.biz
        parts = host.split(".")
        if len(parts) >= 2:
            base = ".".join(parts[-2:])
            if base not in items:
                items.append(base)
        if host and host not in items:
            items.append(host)
    return tuple(items)


async def _fetch_cdp_cookies(ws_url: str) -> list[dict[str, Any]]:
    import websockets

    async with websockets.connect(ws_url, origin=None, max_size=16 * 1024 * 1024, open_timeout=5) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=5)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                result = msg.get("result") or {}
                return list(result.get("cookies") or [])


async def _fetch_cdp_user_agent(ws_url: str) -> str:
    import websockets

    try:
        async with websockets.connect(ws_url, origin=None, max_size=4 * 1024 * 1024, open_timeout=5) as ws:
            await ws.send(json.dumps({"id": 2, "method": "Browser.getVersion"}))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=5)
                msg = json.loads(raw)
                if msg.get("id") == 2:
                    result = msg.get("result") or {}
                    return str(result.get("userAgent") or "")
    except Exception:
        return ""


class BrowserLoginManager:
    """Manages one interactive login helper browser window at a time."""

    def __init__(self, profile_dir: Optional[Path] = None):
        self.profile_dir = Path(profile_dir) if profile_dir else (DATA_DIR / "browser_auth_profile")
        self._proc: Optional[subprocess.Popen] = None
        self._watch_task: Optional[asyncio.Task] = None
        self._port: int = 0
        self._ws_url: str = ""
        self._provider: str = ""
        self._login_url: str = ""
        self._browser_name: str = ""
        self._latest_cookies: list[dict[str, Any]] = []
        self._user_agent: str = ""
        self._completed: bool = False
        self._captured_count: int = 0
        self._message: str = ""
        self._error: str = ""
        self._vault_ref: Optional[CredentialVault] = None

    def status(self) -> dict[str, Any]:
        alive = bool(self._proc and self._proc.poll() is None)
        return {
            "active": alive,
            "provider": self._provider,
            "login_url": self._login_url,
            "browser": self._browser_name,
            "captured_count": self._captured_count,
            "completed": self._completed,
            "message": self._message,
            "error": self._error,
        }

    def _terminate_proc(self) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None

    async def shutdown(self) -> None:
        if self._watch_task and not self._watch_task.done():
            self._watch_task.cancel()
            try:
                await self._watch_task
            except (asyncio.CancelledError, Exception):
                pass
        if not self._completed and self._latest_cookies and self._vault_ref is not None and self._provider:
            try:
                count = self._save_snapshot(self._provider, self._vault_ref, login_url=self._login_url)
                if count > 0:
                    self._captured_count = count
                    self._completed = True
            except Exception:
                pass
        self._terminate_proc()

    async def _discover_ws_url(self, port: int, timeout: float = 12.0) -> str:
        deadline = asyncio.get_running_loop().time() + timeout
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            while asyncio.get_running_loop().time() < deadline:
                if self._proc and self._proc.poll() is not None:
                    raise RuntimeError("Окно браузера закрылось сразу после запуска.")
                try:
                    resp = await client.get(f"http://127.0.0.1:{port}/json/version")
                    if resp.status_code == 200:
                        ws = (resp.json() or {}).get("webSocketDebuggerUrl") or ""
                        if ws:
                            return ws
                except Exception:
                    pass
                await asyncio.sleep(0.35)
        raise RuntimeError("Не удалось подключиться к порту отладки браузера (таймаут).")

    def _save_snapshot(self, provider: str, vault: CredentialVault, login_url: str = "", custom_domain: str = "") -> int:
        filters = _filters_for(provider, login_url=login_url or self._login_url, custom_domain=custom_domain)
        text, count = cdp_cookies_to_netscape(self._latest_cookies, filters)
        if count > 0:
            updates: dict[str, Any] = {"cookies_netscape": text}
            if login_url:
                updates["login_url"] = login_url
            if self._user_agent:
                updates["user_agent"] = self._user_agent
            vault.update(provider, **updates)
        return count

    async def start_session(
        self,
        provider: str,
        login_url: str,
        vault: CredentialVault,
        on_captured_cb: Optional[CaptureCallback] = None,
    ) -> dict[str, Any]:
        browser = find_chromium_browser()
        if not browser:
            if os.environ.get("KADRO_DOCKER") == "1":
                raise RuntimeError(
                    "Сервер запущен внутри Docker-контейнера (без графического браузера). "
                    "Загрузите файл cookies.txt / .torrent прямо в этом окне, либо один раз запустите "
                    "Start_Windows.bat для входа через окно Chrome — сохранённые cookies автоматически "
                    "подхватятся и в Docker!"
                )
            raise RuntimeError(
                "Не найден браузер Chrome, Edge, Brave или Chromium. "
                "Установите Chrome или загрузите файл cookies.txt вручную."
            )

        await self.shutdown()
        target_url = (login_url or "").strip() or PROVIDER_LOGIN_URLS.get(provider, "") or "https://google.com"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        port = _pick_free_port()

        cmd = [
            str(browser),
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "--new-window",
            target_url,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._port = port
        self._provider = provider
        self._login_url = target_url
        self._browser_name = browser.name
        self._latest_cookies = []
        self._completed = False
        self._captured_count = 0
        self._error = ""
        self._vault_ref = vault
        self._message = "Окно входа открыто. Войдите в аккаунт — cookies сохранятся автоматически!"

        try:
            self._ws_url = await self._discover_ws_url(port)
            self._user_agent = await _fetch_cdp_user_agent(self._ws_url)
        except Exception as exc:
            self._error = str(exc)
            self._terminate_proc()
            raise RuntimeError(str(exc)) from exc

        self._watch_task = asyncio.create_task(
            self._watch_session(provider, target_url, vault, on_captured_cb)
        )
        return self.status()

    async def _watch_session(
        self,
        provider: str,
        login_url: str,
        vault: CredentialVault,
        on_captured_cb: Optional[CaptureCallback],
    ) -> None:
        markers = AUTH_COOKIE_MARKERS.get(provider, ())
        filters = _filters_for(provider, login_url=login_url)
        baseline_markers: Optional[dict[str, str]] = None
        vault_cookies = cookies_netscape_to_dict(vault.get(provider).get("cookies_netscape") or "")

        def _is_valid_marker(val: str) -> bool:
            s = (val or "").strip()
            return bool(s and s.lower() != "deleted")

        try:
            while self._proc and self._proc.poll() is None:
                try:
                    cookies = await _fetch_cdp_cookies(self._ws_url)
                    self._latest_cookies = cookies
                    current_markers = {
                        str(c.get("name")): str(c.get("value"))
                        for c in cookies
                        if str(c.get("name")) in markers
                        and (not filters or any(f in str(c.get("domain") or "").lower() for f in filters))
                    }
                    valid_current = {k: v for k, v in current_markers.items() if _is_valid_marker(v)}

                    should_capture = False
                    if baseline_markers is None:
                        baseline_markers = valid_current
                        # Capture immediately if persistent Chrome profile already holds active auth cookies missing from vault
                        if valid_current and (
                            not vault_cookies or any(vault_cookies.get(k) != v for k, v in valid_current.items())
                        ):
                            should_capture = True
                    elif markers and valid_current:
                        changed = any(
                            k not in baseline_markers or baseline_markers[k] != v
                            for k, v in valid_current.items()
                        )
                        if changed:
                            should_capture = True

                    if should_capture:
                        await asyncio.sleep(1.2)
                        try:
                            self._latest_cookies = await _fetch_cdp_cookies(self._ws_url)
                        except Exception:
                            pass
                        count = self._save_snapshot(provider, vault, login_url=login_url)
                        if count > 0:
                            self._captured_count = count
                            self._completed = True
                            self._message = f"Вход выполнен! Автоматически сохранено cookies: {count} шт."
                            self._terminate_proc()
                            if on_captured_cb:
                                await on_captured_cb(provider, count, vault.summary(provider))
                            return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                await asyncio.sleep(1.5)

            # User closed browser window manually — persist latest captured cookies
            if not self._completed and self._latest_cookies:
                count = self._save_snapshot(provider, vault, login_url=login_url)
                if count > 0:
                    self._captured_count = count
                    self._completed = True
                    self._message = f"Окно закрыто. Сохранено cookies: {count} шт."
                    if on_captured_cb:
                        await on_captured_cb(provider, count, vault.summary(provider))
        except asyncio.CancelledError:
            return

    async def finish_session(
        self,
        provider: str,
        vault: CredentialVault,
        custom_domain: str = "",
        login_url: str = "",
    ) -> dict[str, Any]:
        if self._watch_task and not self._watch_task.done():
            self._watch_task.cancel()
            try:
                await self._watch_task
            except (asyncio.CancelledError, Exception):
                pass

        if self._proc and self._proc.poll() is None and self._ws_url:
            try:
                self._latest_cookies = await _fetch_cdp_cookies(self._ws_url)
            except Exception as exc:
                if not self._latest_cookies:
                    self._terminate_proc()
                    raise RuntimeError(f"Не удалось считать cookies из окна браузера: {exc}") from exc

        count = self._save_snapshot(provider, vault, login_url=login_url, custom_domain=custom_domain)
        self._terminate_proc()

        if count == 0:
            raise RuntimeError(
                "Cookies для этого сайта ещё не появились. Убедитесь, что вы вошли в аккаунт в открывшемся окне, и повторите."
            )

        self._captured_count = count
        self._completed = True
        self._message = f"Сохранено cookies: {count} шт."
        return {
            "ok": True,
            "count": count,
            "message": self._message,
            "provider": vault.summary(provider),
        }
