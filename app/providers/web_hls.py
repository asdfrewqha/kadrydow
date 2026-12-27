"""Web/HLS/DASH/direct video+audio downloader powered by yt-dlp + HTTP fallback."""
from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urljoin, urlparse

import httpx

from app.models import TaskRecord
from app.providers.base import (
    DownloadProvider,
    ProgressCb,
    ProviderAuthError,
    ProviderError,
    ResolvedMediaItem,
)
from app.security import cookies_netscape_to_dict, httpx_jar_to_netscape

CAPTCHA_MARKERS = ("cf-mitigated", "cf-turnstile", "g-recaptcha", "hcaptcha", "verify you are human")
DRM_MARKERS = ("com.widevine.alpha", "com.microsoft.playready", "sample-aes", "ext-x-key:method=sample-aes")
M3U8_RE = re.compile(r'https?://[^\s"\'<>\\]+\.m3u8(?:\?[^\s"\'<>\\]*)?', re.IGNORECASE)
MP4_RE = re.compile(r'https?://[^\s"\'<>\\]+\.mp4(?:\?[^\s"\'<>\\]*)?', re.IGNORECASE)
VIDEO_SRC_RE = re.compile(r'<video[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
SOURCE_SRC_RE = re.compile(r'<source[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)


def _check_captcha_or_drm(text: str, headers: Optional[dict[str, str]] = None) -> None:
    hdr_str = " ".join(f"{k}:{v}" for k, v in (headers or {}).items()).lower()
    low = (text or "").lower()
    if "cf-mitigated" in hdr_str or any(m in low for m in CAPTCHA_MARKERS):
        raise ProviderAuthError(
            "Сайт запросил проверку/капчу. Откройте сайт в браузере, пройдите вход и обновите Cookies в настройках."
        )
    if any(m in low for m in DRM_MARKERS):
        raise ProviderError(
            "Обнаружен защищённый поток (DRM). Скачивание DRM-контента не поддерживается.",
            retryable=False,
        )


def download_direct_http(
    url: str,
    dest_file: Path,
    headers: Optional[dict[str, str]] = None,
    cookies: Optional[dict[str, str]] = None,
    progress_cb: ProgressCb = None,
    cancel_event: Optional[threading.Event] = None,
    timeout_seconds: int = 3600,
) -> Path:
    """Download a direct HTTP video file with Range resume into .part -> atomic rename."""
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    part_file = dest_file.with_name(dest_file.name + ".part")
    req_headers = {"User-Agent": "Mozilla/5.0 KadroPipeline/1.0"}
    if headers:
        req_headers.update(headers)

    existing = part_file.stat().st_size if part_file.is_file() else 0
    if existing > 0:
        req_headers["Range"] = f"bytes={existing}-"

    timeout = httpx.Timeout(30.0, read=120.0)
    with httpx.Client(follow_redirects=True, timeout=timeout, trust_env=True, cookies=cookies) as client:
        with client.stream("GET", url, headers=req_headers) as resp:
            if resp.status_code in (401, 403):
                raise ProviderAuthError("Доступ отклонён (401/403). Обновите вход/Cookies для площадки.")
            if resp.status_code == 416:
                # Already completely downloaded
                if part_file.is_file() and part_file.stat().st_size > 1024:
                    part_file.replace(dest_file)
                    return dest_file
                existing = 0
                req_headers.pop("Range", None)
                return download_direct_http(url, dest_file, headers, cookies, progress_cb, cancel_event, timeout_seconds)
            resp.raise_for_status()

            mode = "ab" if resp.status_code == 206 and existing > 0 else "wb"
            if mode == "wb":
                existing = 0
            content_len = int(resp.headers.get("content-length") or 0)
            total = existing + content_len if content_len > 0 else 0
            downloaded = existing

            with part_file.open(mode) as handle:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if cancel_event and cancel_event.is_set():
                        raise InterruptedError("Загрузка остановлена пользователем")
                    handle.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        if total > 0:
                            pct = min(99.0, (downloaded / total) * 100.0)
                            progress_cb(
                                pct,
                                f"Скачивание: {downloaded / (1024**2):.1f} / {total / (1024**2):.1f} МБ",
                            )
                        else:
                            progress_cb(50.0, f"Скачивание: {downloaded / (1024**2):.1f} МБ")

    if not part_file.is_file() or part_file.stat().st_size < 1024:
        raise ProviderError("Скачанный файл пустой или слишком маленький")
    part_file.replace(dest_file)
    if progress_cb:
        progress_cb(100.0, f"Скачано: {dest_file.name}")
    return dest_file


class WebHlsProvider(DownloadProvider):
    name = "generic"

    async def login_with_password(
        self,
        site_url: str,
        username: str,
        password: str,
        vault_key: str = "kinogo",
    ) -> dict[str, Any]:
        """Log in via standard DLE / HTML login form and verify returned session cookies."""
        url = (site_url or "").strip()
        if not url.startswith("http"):
            raise ProviderAuthError("Укажите корректный адрес сайта (https://...).")
        host = urlparse(url).netloc.lower()
        base_dom = ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0, trust_env=True, headers=headers) as client:
            init = await client.get(url)
            _check_captcha_or_drm(init.text, {k.lower(): v for k, v in init.headers.items()})
            initial_keys = {c.name for c in client.cookies.jar}
            charset = "cp1251" if "windows-1251" in init.text[:1500].lower() else "utf-8"

            encoded = urlencode(
                {
                    "login_name": username,
                    "login_password": password,
                    "login": "submit",
                },
                encoding=charset,
                errors="replace",
            ).encode("ascii")

            resp = await client.post(
                url,
                content=encoded,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": url},
            )
            _check_captcha_or_drm(resp.text, {k.lower(): v for k, v in resp.headers.items()})

            netscape_text, count = httpx_jar_to_netscape(client.cookies.jar, base_dom)
            ck_dict = cookies_netscape_to_dict(netscape_text)
            new_keys = set(ck_dict.keys()) - initial_keys
            dle_ok = bool(ck_dict.get("dle_user_id") and ck_dict.get("dle_password"))
            if not dle_ok and not new_keys:
                raise ProviderAuthError(
                    "Не удалось подтвердить вход по логину/паролю на этом сайте. "
                    "Используйте кнопку «🌐 Открыть окно входа» выше."
                )

            self.vault.update(
                vault_key,
                username=username,
                password=password,
                login_url=url,
                cookies_netscape=netscape_text,
            )
            return {
                "ok": True,
                "cookie_count": count,
                "message": f"Вход выполнен! Сохранено cookies: {count} шт.",
            }

    def _vault_key(self, task_provider: str, url: str) -> str:
        if task_provider in ("kinogo", "kinopub", "rutracker"):
            return task_provider
        host = urlparse(url).netloc.lower()
        if "kinogo" in host:
            return "kinogo"
        if "kino.watch" in host or "kinopub" in host:
            return "kinopub"
        return "generic"

    async def resolve(self, task: TaskRecord) -> list[ResolvedMediaItem]:
        url = (task.source_url or "").strip()
        if not url:
            raise ProviderError("Не указана ссылка на видео", retryable=False)

        vkey = self._vault_key(task.provider, url)
        creds = self.vault.get(vkey)
        cookies_ns = creds.get("cookies_netscape") or ""

        # Check playlist/series structure cheaply with yt-dlp if possible
        if self.settings.auto_expand_series and task.is_series and not task.episode:
            episodes = self._probe_ytdlp_playlist(url, task, vkey)
            if len(episodes) >= 2:
                return episodes

        return [
            ResolvedMediaItem(
                item_id=task.item_id,
                title=task.title,
                season=task.season,
                episode=task.episode,
                download_url=url,
                ext=".mp4",
                is_hls=".m3u8" in url.lower(),
                cookies_netscape=cookies_ns,
                meta={"vault_key": vkey},
            )
        ]

    def _probe_ytdlp_playlist(self, url: str, task: TaskRecord, vkey: str) -> list[ResolvedMediaItem]:
        import yt_dlp

        ck_path = self.vault.export_cookies_tempfile(vkey)
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
            "socket_timeout": 20,
        }
        if ck_path:
            opts["cookiefile"] = str(ck_path)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            entries = info.get("entries") if isinstance(info, dict) else None
            if not entries:
                return []
            items: list[ResolvedMediaItem] = []
            for idx, entry in enumerate(entries, start=1):
                if not entry:
                    continue
                eurl = entry.get("url") or entry.get("webpage_url") or url
                if not str(eurl).startswith("http"):
                    eurl = urljoin(url, str(eurl))
                season = int(entry.get("season_number") or 1)
                episode = int(entry.get("episode_number") or idx)
                item_id = f"{task.certificate_number}_s{season:02d}e{episode:02d}"
                items.append(
                    ResolvedMediaItem(
                        item_id=item_id,
                        title=entry.get("title") or f"{task.title} S{season:02d}E{episode:02d}",
                        season=season,
                        episode=episode,
                        download_url=str(eurl),
                        ext=".mp4",
                        meta={"vault_key": vkey},
                    )
                )
            return items
        except Exception:
            return []
        finally:
            if ck_path:
                ck_path.unlink(missing_ok=True)

    def _extract_html_media_url(self, page_url: str, vkey: str) -> tuple[str, dict[str, str]]:
        """Inspect ordinary HTML page with user cookies for unencrypted <video>/.m3u8/.mp4 links."""
        creds = self.vault.get(vkey)
        cookies = cookies_netscape_to_dict(creds.get("cookies_netscape") or "")
        headers = {"User-Agent": "Mozilla/5.0 KadroPipeline/1.0", "Referer": page_url}
        with httpx.Client(follow_redirects=True, timeout=25.0, trust_env=True, cookies=cookies) as client:
            resp = client.get(page_url, headers=headers)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            _check_captcha_or_drm(resp.text, hdrs)
            if resp.status_code in (401, 403):
                raise ProviderAuthError("Сайт требует авторизации. Обновите вход/Cookies в настройках.")
            resp.raise_for_status()
            html = resp.text

        for pattern in (M3U8_RE, MP4_RE):
            matches = pattern.findall(html)
            if matches:
                return matches[0], headers
        for pattern in (VIDEO_SRC_RE, SOURCE_SRC_RE):
            m = pattern.search(html)
            if m:
                return urljoin(page_url, m.group(1)), headers
        raise ProviderError(
            "На странице не найден открытый видеопоток (MP4/HLS). Проверьте вход или используйте другой источник.",
            retryable=False,
        )

    def download_with_ytdlp(
        self,
        url: str,
        dest_file: Path,
        vkey: str = "generic",
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> Path:
        import yt_dlp

        dest_file.parent.mkdir(parents=True, exist_ok=True)
        outtmpl = str(dest_file.with_suffix("")) + ".%(ext)s"
        ck_path = self.vault.export_cookies_tempfile(vkey)

        def _hook(d: dict[str, Any]) -> None:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Загрузка остановлена пользователем")
            if not progress_cb:
                return
            st = d.get("status")
            if st == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                dl = d.get("downloaded_bytes") or 0
                pct = (dl / total * 95.0) if total else 50.0
                spd = d.get("speed")
                spd_txt = f" · {spd / (1024**2):.1f} МБ/с" if spd else ""
                progress_cb(min(95.0, pct), f"Скачивание (видео+звук): {pct:.0f}%{spd_txt}")
            elif st == "finished":
                progress_cb(96.0, "Объединение видео и аудиодорожек...")

        # Prefer SDR video WITH audio; fall back cleanly to best available video+audio
        fmt = (
            "bestvideo[dynamic_range=SDR][height<=1080]+bestaudio/"
            "best[dynamic_range=SDR][height<=1080]/"
            "bestvideo[height<=1080]+bestaudio/"
            "best/bestvideo+bestaudio"
        )
        opts: dict[str, Any] = {
            "format": fmt,
            "outtmpl": outtmpl,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 3,
            "fragment_retries": 5,
            "socket_timeout": 30,
            "progress_hooks": [_hook],
        }
        if self.resolver.ffmpeg:
            opts["ffmpeg_location"] = str(self.resolver.ffmpeg.parent)
        if ck_path:
            opts["cookiefile"] = str(ck_path)
        else:
            creds = self.vault.get(vkey)
            if creds.get("username") and creds.get("password"):
                opts["username"] = creds["username"]
                opts["password"] = creds["password"]
        if extra_headers:
            opts["http_headers"] = extra_headers

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
        except InterruptedError:
            raise
        except Exception as exc:
            msg = str(exc)
            _check_captcha_or_drm(msg)
            raise ProviderError(f"Ошибка загрузки yt-dlp: {msg[:300]}") from exc
        finally:
            if ck_path:
                ck_path.unlink(missing_ok=True)

        # Locate resulting output file
        if dest_file.is_file() and dest_file.stat().st_size > 1024:
            if progress_cb:
                progress_cb(100.0, f"Скачано: {dest_file.name}")
            return dest_file
        for candidate in dest_file.parent.glob(f"{dest_file.stem}.*"):
            if candidate.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov", ".ts") and candidate.stat().st_size > 1024:
                if progress_cb:
                    progress_cb(100.0, f"Скачано: {candidate.name}")
                return candidate
        raise ProviderError("Загрузчик завершился, но видеофайл не создан")

    def download_item(
        self,
        item: ResolvedMediaItem,
        dest_dir: Path,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / f"{item.item_id}{item.ext or '.mp4'}"
        vkey = str(item.meta.get("vault_key") or "generic")
        url = item.download_url

        if url.lower().split("?")[0].endswith((".mp4", ".mkv", ".mov", ".avi", ".webm")):
            creds = self.vault.get(vkey)
            cookies = cookies_netscape_to_dict(item.cookies_netscape or creds.get("cookies_netscape") or "")
            return download_direct_http(url, dest_file, item.headers, cookies, progress_cb, cancel_event)

        try:
            return self.download_with_ytdlp(url, dest_file, vkey=vkey, progress_cb=progress_cb, cancel_event=cancel_event, extra_headers=item.headers)
        except ProviderAuthError:
            raise
        except ProviderError as ytdlp_err:
            if item.is_hls:
                raise ytdlp_err
            # Try standard HTML video/m3u8 extraction fallback
            media_url, hdrs = self._extract_html_media_url(url, vkey)
            if media_url.lower().split("?")[0].endswith(".mp4"):
                creds = self.vault.get(vkey)
                cookies = cookies_netscape_to_dict(creds.get("cookies_netscape") or "")
                return download_direct_http(media_url, dest_file, hdrs, cookies, progress_cb, cancel_event)
            return self.download_with_ytdlp(media_url, dest_file, vkey=vkey, progress_cb=progress_cb, cancel_event=cancel_event, extra_headers=hdrs)
