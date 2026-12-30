"""Encrypted credential & cookie storage (OS keyring + Fernet fallback) and cookie conversion helpers."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

from app.config import DATA_DIR, is_windows

SERVICE_NAME = "KadroPipeline"
KNOWN_PROVIDERS = ("kinopub", "rutracker", "kinogo", "generic")

PROVIDER_DOMAINS: dict[str, tuple[str, ...]] = {
    "kinopub": ("kino.watch", "kinopub", "service-kp.com", "kpdl.link"),
    "rutracker": ("rutracker.org", "rutracker.net", "rutracker.nl", "rutracker"),
    "kinogo": ("kinogo",),
    "generic": (),
}

PROVIDER_LOGIN_URLS: dict[str, str] = {
    "kinopub": "https://kino.watch/user/login",
    "rutracker": "https://rutracker.org/forum/login.php",
    "kinogo": "https://mov.kinogo1.biz/",
    "generic": "",
}


def normalize_cookie_input(raw_text: str, default_domain: str = "") -> str:
    """Accept Netscape cookies.txt text, JSON export, or raw 'Cookie: a=b; c=d' header and return Netscape format."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if any("\t" in ln and not ln.startswith("#") for ln in lines):
        out_lines = ["# Netscape HTTP Cookie File"]
        for ln in lines:
            if ln.startswith("#HttpOnly_"):
                out_lines.append(ln)
            elif ln.startswith("#"):
                continue
            else:
                parts = ln.split("\t")
                if len(parts) >= 7:
                    out_lines.append(ln)
        return "\n".join(out_lines) + "\n"

    if text.startswith("[") and text.endswith("]"):
        try:
            items = json.loads(text)
            if isinstance(items, list) and all(isinstance(i, dict) for i in items):
                out_lines = ["# Netscape HTTP Cookie File"]
                for c in items:
                    domain = str(c.get("domain") or default_domain or "")
                    if not domain:
                        continue
                    include_sub = "TRUE" if domain.startswith(".") else "FALSE"
                    path = str(c.get("path") or "/")
                    secure = "TRUE" if c.get("secure") else "FALSE"
                    expiry = int(float(c.get("expirationDate") or c.get("expires") or 0))
                    name = str(c.get("name") or "")
                    value = str(c.get("value") or "")
                    if name:
                        out_lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expiry}\t{name}\t{value}")
                return "\n".join(out_lines) + "\n"
        except (ValueError, TypeError):
            pass

    header = text
    if header.lower().startswith("cookie:"):
        header = header[7:].strip()
    if not default_domain:
        default_domain = ".example.com"
    domain = default_domain if default_domain.startswith(".") else f".{default_domain}"
    out_lines = ["# Netscape HTTP Cookie File"]
    for pair in header.split(";"):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            out_lines.append(f"{domain}\tTRUE\t/\tTRUE\t0\t{k}\t{v}")
    if len(out_lines) == 1:
        return ""
    return "\n".join(out_lines) + "\n"


def cookies_netscape_to_dict(netscape_text: str, domain_hint: str = "") -> dict[str, str]:
    """Convert Netscape cookies.txt string to a simple {name: value} dict for httpx."""
    cookies: dict[str, str] = {}
    hint = domain_hint.lower().lstrip(".")
    for raw_line in (netscape_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, _, name, value = parts[:7]
        if hint and hint not in domain.lower():
            continue
        cookies[name] = value
    return cookies


def httpx_jar_to_netscape(jar: Any, domain_filter: str = "") -> tuple[str, int]:
    """Convert an http.cookiejar.CookieJar (e.g. httpx client.cookies.jar) to Netscape format safely."""
    flt = domain_filter.lower().strip()
    lines = ["# Netscape HTTP Cookie File"]
    count = 0
    for cookie in jar:
        domain = str(getattr(cookie, "domain", "") or "")
        if flt and flt not in domain.lower():
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(getattr(cookie, "path", "/") or "/")
        secure = "TRUE" if getattr(cookie, "secure", False) else "FALSE"
        expires_raw = getattr(cookie, "expires", 0)
        expires = int(expires_raw) if expires_raw else 0
        name = str(getattr(cookie, "name", "") or "")
        value = str(getattr(cookie, "value", "") or "")
        if name:
            lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
            count += 1
    return "\n".join(lines) + "\n", count


class CredentialVault:
    """Thread-safe encrypted vault backed by OS keyring with automatic Fernet fallback."""

    def __init__(self, vault_dir: Optional[Path] = None, force_file_fallback: bool = False):
        self._lock = threading.RLock()
        self._dir = Path(vault_dir) if vault_dir else DATA_DIR
        self._dir.mkdir(parents=True, exist_ok=True)
        self._enc_path = self._dir / "vault.enc"
        self._key_path = self._dir / ".vault.key"
        self._force_file = force_file_fallback
        self._backend = "fernet_file" if force_file_fallback else self._detect_keyring()
        if self._backend == "keyring":
            self._sync_keyring_and_file()

    def _merge_records(self, file_data: dict[str, Any], kr_data: dict[str, Any]) -> dict[str, Any]:
        """Merge vault.enc and OS keyring without losing cookies/tokens saved in Docker or Native mode."""
        if not file_data:
            return dict(kr_data)
        if not kr_data:
            return dict(file_data)
        merged = dict(file_data)
        for k, v in kr_data.items():
            if v in (None, ""):
                # Keep non-empty value from file_data when keyring field is blank
                continue
            merged[k] = v
        return merged

    def _read_keyring_raw(self, key: str) -> dict[str, Any]:
        import keyring

        raw = keyring.get_password(SERVICE_NAME, key)
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def _sync_keyring_and_file(self) -> None:
        """Mirror existing OS keyring entries into encrypted vault.enc so Docker and Native share credentials."""
        with self._lock:
            try:
                file_store = self._read_file_store()
                changed = False
                for key in KNOWN_PROVIDERS:
                    kr_data = self._read_keyring_raw(key)
                    f_data = dict(file_store.get(key) or {})
                    merged = self._merge_records(f_data, kr_data)
                    if merged and merged != f_data:
                        file_store[key] = merged
                        changed = True
                if changed:
                    self._write_file_store(file_store)
            except Exception:
                # Non-fatal: individual get/set handle fallback cleanly
                pass

    def _detect_keyring(self) -> str:
        try:
            import keyring

            backend = keyring.get_keyring()
            mod_name = type(backend).__module__.lower()
            if "fail" in mod_name or "null" in mod_name:
                return "fernet_file"
            keyring.get_password(SERVICE_NAME, "__probe__")
            return "keyring"
        except Exception:
            return "fernet_file"

    @property
    def backend_name(self) -> str:
        return self._backend

    def _get_fernet(self) -> Fernet:
        if not self._key_path.exists():
            key = Fernet.generate_key()
            self._key_path.write_bytes(key)
            if not is_windows():
                try:
                    self._key_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
        return Fernet(self._key_path.read_bytes().strip())

    def _read_file_store(self) -> dict[str, Any]:
        if not self._enc_path.exists():
            return {}
        try:
            decrypted = self._get_fernet().decrypt(self._enc_path.read_bytes())
            data = json.loads(decrypted.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (InvalidToken, ValueError, OSError):
            return {}

    def _write_file_store(self, data: dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        encrypted = self._get_fernet().encrypt(raw)
        tmp = self._enc_path.with_suffix(".tmp")
        tmp.write_bytes(encrypted)
        if not is_windows():
            try:
                tmp.chmod(stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        tmp.replace(self._enc_path)

    def get(self, provider: str) -> dict[str, Any]:
        key = provider.lower().strip()
        with self._lock:
            file_data = dict(self._read_file_store().get(key) or {})
            if self._backend == "keyring":
                try:
                    kr_data = self._read_keyring_raw(key)
                    return self._merge_records(file_data, kr_data)
                except Exception:
                    self._backend = "fernet_file"
            return file_data

    def set(self, provider: str, payload: dict[str, Any]) -> None:
        key = provider.lower().strip()
        with self._lock:
            clean = dict(payload or {})
            # Always mirror into encrypted vault.enc so Docker containers share credentials with Native OS
            store = self._read_file_store()
            store[key] = clean
            self._write_file_store(store)
            if self._backend == "keyring":
                try:
                    import keyring

                    keyring.set_password(SERVICE_NAME, key, json.dumps(clean, ensure_ascii=False))
                except Exception:
                    self._backend = "fernet_file"

    def update(self, provider: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            current = self.get(provider)
            for k, v in fields.items():
                if v is not None:
                    current[k] = v
            self.set(provider, current)
            return current

    def delete(self, provider: str) -> None:
        key = provider.lower().strip()
        with self._lock:
            store = self._read_file_store()
            if key in store:
                del store[key]
                self._write_file_store(store)
            if self._backend == "keyring":
                try:
                    import keyring

                    keyring.delete_password(SERVICE_NAME, key)
                except Exception:
                    pass

    def summary(self, provider: str) -> dict[str, Any]:
        data = self.get(provider)
        cookies_text = data.get("cookies_netscape") or ""
        cookie_count = sum(
            1
            for ln in cookies_text.splitlines()
            if ln.strip() and (ln.startswith("#HttpOnly_") or not ln.startswith("#"))
        )
        has_token = bool(data.get("api_token"))
        has_user = bool(data.get("username"))
        has_pass = bool(data.get("password"))
        has_active_session = has_token or cookie_count > 0
        return {
            "provider": provider,
            "login_url": data.get("login_url") or PROVIDER_LOGIN_URLS.get(provider, ""),
            "has_username": has_user,
            "username": data.get("username") or "",
            "has_password": has_pass,
            "has_api_token": has_token,
            "has_cookies": cookie_count > 0,
            "cookie_count": cookie_count,
            "has_active_session": has_active_session,
            "torznab_url": str(data.get("torznab_url") or data.get("api_url") or ""),
            "backend": self._backend,
            "configured": has_active_session or (has_user and has_pass) or bool(data.get("torznab_url") or data.get("api_url")),
        }

    def all_summaries(self) -> list[dict[str, Any]]:
        return [self.summary(p) for p in KNOWN_PROVIDERS]

    def export_cookies_tempfile(self, provider: str) -> Optional[Path]:
        """Write a restrictive temporary cookies.txt file for yt-dlp. Caller deletes it."""
        data = self.get(provider)
        text = (data.get("cookies_netscape") or "").strip()
        if not text:
            return None
        fd, path_str = tempfile.mkstemp(prefix=f"kadro_ck_{provider}_", suffix=".txt")
        path = Path(path_str)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text + "\n")
            if not is_windows():
                try:
                    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
            return path
        except Exception:
            path.unlink(missing_ok=True)
            raise


def import_cookies_from_browser(
    browser: str,
    provider: str,
    domain_filter: str = "",
) -> tuple[str, int]:
    """Extract cookies from a local browser using yt_dlp's cookie reader."""
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except ImportError as exc:
        raise RuntimeError("Пакет yt-dlp не установлен. Установите зависимости.") from exc

    try:
        jar = extract_cookies_from_browser(browser_name=browser)
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if any(tok in low for tok in ("could not copy", "cookie database", "dpapi", "app-bound", "decrypt", "permission denied")):
            raise RuntimeError(
                f"Браузер {browser} заблокировал базу cookies или использует шифрование App-Bound. "
                "Используйте кнопку «🌐 Открыть окно входа» выше (закрывать ваш Chrome не нужно!) "
                "или загрузите файл cookies.txt."
            ) from exc
        raise RuntimeError(
            f"Не удалось прочитать cookies из {browser}. Попробуйте «🌐 Открыть окно входа» или импорт cookies.txt. ({msg})"
        ) from exc

    filters: tuple[str, ...]
    if domain_filter.strip():
        filters = tuple(d.strip().lower() for d in domain_filter.split(",") if d.strip())
    else:
        filters = PROVIDER_DOMAINS.get(provider, ())

    lines = ["# Netscape HTTP Cookie File"]
    count = 0
    for cookie in jar:
        dom = (cookie.domain or "").lower()
        if filters and not any(f in dom for f in filters):
            continue
        include_sub = "TRUE" if cookie.domain.startswith(".") else "FALSE"
        secure = "TRUE" if cookie.secure else "FALSE"
        expires = int(cookie.expires or 0)
        lines.append(
            f"{cookie.domain}\t{include_sub}\t{cookie.path or '/'}\t{secure}\t{expires}\t{cookie.name}\t{cookie.value}"
        )
        count += 1
    if count == 0:
        raise RuntimeError(
            f"В браузере {browser} не найдено cookies для площадки «{provider}». "
            "Используйте кнопку «🌐 Открыть окно входа» или войдите в браузере и повторите."
        )
    return "\n".join(lines) + "\n", count
