"""Web/HLS/DASH/direct video+audio downloader powered by yt-dlp + HTTP fallback."""
from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse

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

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CAPTCHA_MARKERS = ("cf-mitigated", "cf-turnstile", "g-recaptcha", "hcaptcha", "verify you are human")
DRM_MARKERS = ("com.widevine.alpha", "com.microsoft.playready", "sample-aes", "ext-x-key:method=sample-aes")
AD_URL_MARKERS = ("vast", "preroll", "adfox", "doubleclick", "yandex", "googlesyndication", "mc.yandex")
SKIP_IFRAME_MARKERS = ("google", "yandex", "vk.com/widget", "facebook", "twitter", "telegram", "recaptcha", "hcaptcha", "turnstile", "about:blank")
M3U8_RE = re.compile(r'https?://[^\s"\'<>\\]+\.m3u8(?:\?[^\s"\'<>\\]*)?', re.IGNORECASE)
MP4_RE = re.compile(r'https?://[^\s"\'<>\\]+\.mp4(?:\?[^\s"\'<>\\]*)?', re.IGNORECASE)
PLAYERJS_Q_RE = re.compile(r'\[(\d{3,4})p[^\]]*\]\s*(https?://[^\s,"\']+\.(?:m3u8|mp4)[^\s,"\']*)', re.IGNORECASE)
IFRAME_SRC_RE = re.compile(r'<iframe[^>]+(?:src|data-src)=["\']([^"\']+)["\']', re.IGNORECASE)
ALT_PLAYER_LINK_RE = re.compile(r'<a[^>]+class=["\'][^"\']*short-title[^"\']*["\'][^>]+href=["\']([^"\']+)["\']', re.IGNORECASE)
VIDEO_SRC_RE = re.compile(r'<video[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
SOURCE_SRC_RE = re.compile(r'<source[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)


def extract_direct_stream_from_html(html: str, base_url: str, prefer_sdr: bool = True) -> Optional[str]:
    """Extract best unencrypted .m3u8 or .mp4 stream URL from player HTML/JS."""
    text = (html or "").replace(r"\/", "/")

    # 1. PlayerJS quality map ([1080p]https://..., [720p]https://...)
    pj_matches = PLAYERJS_Q_RE.findall(text)
    if pj_matches:
        def _q_rank(item: tuple[str, str]) -> int:
            q_str, u = item
            q = int(q_str) if q_str.isdigit() else 0
            low_u = u.lower()
            if prefer_sdr and any(tok in low_u for tok in ("hdr", "dovi", "2160")):
                return 10
            if q == 1080:
                return 100
            if q == 720:
                return 80
            if q == 480:
                return 60
            if q >= 2160:
                return 40
            return 50

        pj_valid = [(q, u) for q, u in pj_matches if not any(ad in u.lower() for ad in AD_URL_MARKERS)]
        if pj_valid:
            pj_valid.sort(key=_q_rank, reverse=True)
            return pj_valid[0][1]

    # 2. Direct .m3u8 URLs (prefer plain .m3u8 paths over query wrappers like dl.showvid.ws/x-px?m=...)
    raw_m3u8s = [u for u in M3U8_RE.findall(text) if not any(ad in u.lower() for ad in AD_URL_MARKERS)]
    direct_m3u8s: list[str] = []
    wrapped_m3u8s: list[str] = []
    for u in raw_m3u8s:
        parsed = urlparse(u)
        if parsed.path.lower().endswith(".m3u8") and "x-px" not in parsed.path.lower():
            direct_m3u8s.append(u)
        else:
            qs = parse_qs(parsed.query)
            inner = qs.get("m", [""])[0]
            if inner:
                unq = unquote(inner)
                if unq.startswith("http") and ".m3u8" in unq.lower():
                    wrapped_m3u8s.append(unq)
            else:
                wrapped_m3u8s.append(u)
    if direct_m3u8s:
        return direct_m3u8s[0]
    if wrapped_m3u8s:
        return wrapped_m3u8s[0]

    # 3. Direct .mp4 URLs
    mp4s = [
        u
        for u in MP4_RE.findall(text)
        if not any(ad in u.lower() for ad in AD_URL_MARKERS) and not u.lower().endswith("/master.mp4")
    ]
    if mp4s:
        return mp4s[0]

    # 4. Standard <video src> / <source src>
    for pattern in (VIDEO_SRC_RE, SOURCE_SRC_RE):
        m = pattern.search(text)
        if m:
            src = m.group(1).strip()
            if src and not src.startswith("blob:"):
                return urljoin(base_url, src)
    return None


def _parse_hls_attrs(attr_str: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', attr_str or ""):
        attrs[m.group(1).upper()] = m.group(3) if m.group(3) is not None else m.group(2).strip()
    return attrs


def resolve_hls_master_streams(
    m3u8_url: str,
    headers: Optional[dict[str, str]] = None,
    prefer_sdr: bool = True,
) -> tuple[str, Optional[str]]:
    """Resolve best <=1080p SDR video variant + Russian external audio from an HLS master playlist."""
    if not (m3u8_url or "").startswith("http"):
        return m3u8_url, None
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(10.0, connect=5.0),
            trust_env=True,
            headers=headers or {"User-Agent": BROWSER_UA},
        ) as client:
            resp = client.get(m3u8_url)
    except Exception:
        return m3u8_url, None

    if resp.status_code != 200 or "#EXT-X-STREAM-INF" not in (resp.text or ""):
        return m3u8_url, None

    base_url = str(resp.url)
    lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]

    audio_tracks: list[dict[str, str]] = []
    variants: list[dict[str, Any]] = []
    for i, ln in enumerate(lines):
        if ln.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_hls_attrs(ln[len("#EXT-X-MEDIA:") :])
            if attrs.get("TYPE", "").upper() == "AUDIO" and attrs.get("URI"):
                audio_tracks.append(
                    {
                        "group": attrs.get("GROUP-ID", ""),
                        "lang": attrs.get("LANGUAGE", "").lower(),
                        "name": attrs.get("NAME", ""),
                        "default": attrs.get("DEFAULT", "").upper(),
                        "uri": urljoin(base_url, attrs["URI"]),
                    }
                )
        elif ln.startswith("#EXT-X-STREAM-INF:") and i + 1 < len(lines):
            nxt = lines[i + 1]
            if nxt.startswith("#"):
                continue
            attrs = _parse_hls_attrs(ln[len("#EXT-X-STREAM-INF:") :])
            res = attrs.get("RESOLUTION", "")
            height = 0
            if "x" in res.lower():
                try:
                    height = int(res.lower().split("x", 1)[1])
                except ValueError:
                    height = 0
            try:
                bw = int(attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH") or "0")
            except ValueError:
                bw = 0
            codecs = attrs.get("CODECS", "").lower()
            is_hdr_codec = any(tok in codecs for tok in ("hev1.2", "hvc1.2", "dvh1", "dvhe"))
            variants.append(
                {
                    "uri": urljoin(base_url, nxt),
                    "height": height,
                    "bandwidth": bw,
                    "audio_group": attrs.get("AUDIO", ""),
                    "is_hdr": is_hdr_codec,
                }
            )

    if not variants:
        return m3u8_url, None

    def _rank_variant(v: dict[str, Any]) -> tuple[int, int, int]:
        h = int(v["height"])
        sdr_ok = 1 if (not prefer_sdr or not v["is_hdr"]) else 0
        h_score = h if (0 < h <= 1080) else (-h if h > 1080 else 1)
        return (sdr_ok, h_score, int(v["bandwidth"]))

    best_v = max(variants, key=_rank_variant)
    best_audio_url: Optional[str] = None
    group = best_v["audio_group"]
    candidates = [a for a in audio_tracks if not group or a["group"] == group] or audio_tracks
    if candidates:
        def _rank_audio(a: dict[str, str]) -> tuple[int, int]:
            lang = a["lang"]
            name_low = a["name"].lower()
            is_ru = 1 if (lang.startswith("ru") or "rus" in name_low or "рус" in name_low) else 0
            is_def = 1 if a["default"] == "YES" else 0
            return (is_ru, is_def)

        best_audio_url = max(candidates, key=_rank_audio)["uri"]

    return str(best_v["uri"]), best_audio_url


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
    timeout_seconds: int = 1800,
    stall_timeout_seconds: int = 180,
) -> Path:
    """Download a direct HTTP video file with Range resume and strict total/stall timeouts."""
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    part_file = dest_file.with_name(dest_file.name + ".part")
    req_headers = {"User-Agent": "Mozilla/5.0 KadroPipeline/1.0"}
    if headers:
        req_headers.update(headers)

    existing = part_file.stat().st_size if part_file.is_file() else 0
    if existing > 0:
        req_headers["Range"] = f"bytes={existing}-"

    read_to = max(5.0, min(120.0, float(stall_timeout_seconds)))
    timeout = httpx.Timeout(30.0, read=read_to)
    start_ts = time.monotonic()
    deadline = start_ts + max(1.0, float(timeout_seconds))
    last_chunk_ts = start_ts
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
                return download_direct_http(
                    url, dest_file, headers, cookies, progress_cb, cancel_event, timeout_seconds, stall_timeout_seconds
                )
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
                    now = time.monotonic()
                    if now > deadline:
                        raise ProviderError(f"Превышен таймаут HTTP-загрузки ({timeout_seconds} с)")
                    if chunk:
                        last_chunk_ts = now
                    elif (now - last_chunk_ts) > stall_timeout_seconds:
                        raise ProviderError(f"HTTP-загрузка зависла без данных ({stall_timeout_seconds} с)")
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
        """Inspect HTML page (plus DLE/Kinogo alternate player tabs & iframes) for unencrypted MP4/HLS."""
        creds = self.vault.get(vkey)
        cookies = cookies_netscape_to_dict(creds.get("cookies_netscape") or "")
        base_headers = {"User-Agent": BROWSER_UA, "Referer": page_url}

        def _norm_url(raw_u: str, parent: str) -> str:
            u = raw_u.strip()
            if u.startswith("//"):
                return f"{urlparse(parent).scheme or 'https'}:{u}"
            return urljoin(parent, u)

        def _origin_headers(ref_url: str) -> dict[str, str]:
            p = urlparse(ref_url)
            origin = f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ref_url
            return {"User-Agent": BROWSER_UA, "Referer": f"{origin}/", "Origin": origin}

        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(12.0, connect=6.0), trust_env=True, cookies=cookies) as client:
            resp = client.get(page_url, headers=base_headers)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            _check_captcha_or_drm(resp.text, hdrs)
            if resp.status_code in (401, 403):
                raise ProviderAuthError("Сайт требует авторизации. Обновите вход/Cookies в настройках.")
            resp.raise_for_status()
            html = resp.text

            # 1. Direct stream on main page
            direct = extract_direct_stream_from_html(html, page_url, prefer_sdr=self.settings.prefer_sdr)
            if direct:
                return direct, _origin_headers(page_url)

            iframe_candidates: list[tuple[str, str]] = []
            seen_iframes: set[str] = set()

            def _add_iframe(raw_src: str, parent: str, prioritize: bool = False) -> None:
                u = _norm_url(raw_src, parent)
                low = u.lower()
                if not u.startswith("http") or any(m in low for m in SKIP_IFRAME_MARKERS):
                    return
                if u in seen_iframes:
                    return
                seen_iframes.add(u)
                if prioritize:
                    iframe_candidates.insert(0, (u, parent))
                else:
                    iframe_candidates.append((u, parent))

            for src in IFRAME_SRC_RE.findall(html):
                _add_iframe(src, page_url)

            # 2. Follow alternate DLE / Kinogo player tabs (e.g. /kinogo-usa), skipping trailers
            alt_links: list[str] = []
            seen_alts: set[str] = {page_url}
            for href in ALT_PLAYER_LINK_RE.findall(html):
                alt_u = _norm_url(href, page_url)
                low_alt = alt_u.lower()
                if not alt_u.startswith("http") or "trailer" in low_alt or alt_u in seen_alts:
                    continue
                seen_alts.add(alt_u)
                alt_links.append(alt_u)

            for alt_url in alt_links[:4]:
                try:
                    ar = client.get(alt_url, headers={"User-Agent": BROWSER_UA, "Referer": page_url})
                    _check_captcha_or_drm(ar.text, {k.lower(): v for k, v in ar.headers.items()})
                    if ar.status_code != 200:
                        continue
                    alt_direct = extract_direct_stream_from_html(ar.text, alt_url, prefer_sdr=self.settings.prefer_sdr)
                    if alt_direct:
                        return alt_direct, _origin_headers(alt_url)
                    for src in IFRAME_SRC_RE.findall(ar.text):
                        # Prioritize alternate player iframes (e.g. delivembd/collaps) above JS-obfuscated primary
                        _add_iframe(src, alt_url, prioritize=True)
                except ProviderAuthError:
                    raise
                except Exception:
                    continue

            # 3. Inspect candidate player iframes (Referer propagated from parent page)
            for ifr_url, parent_url in iframe_candidates[:6]:
                try:
                    ir = client.get(ifr_url, headers={"User-Agent": BROWSER_UA, "Referer": parent_url})
                    _check_captcha_or_drm(ir.text, {k.lower(): v for k, v in ir.headers.items()})
                    if ir.status_code != 200:
                        continue
                    ifr_direct = extract_direct_stream_from_html(ir.text, str(ir.url), prefer_sdr=self.settings.prefer_sdr)
                    if ifr_direct:
                        return ifr_direct, _origin_headers(str(ir.url))
                except ProviderAuthError:
                    raise
                except Exception:
                    continue

        raise ProviderError(
            "На странице не найден открытый видеопоток (MP4/HLS). Проверьте вход или используйте другой источник.",
            retryable=False,
        )

    def _probe_hls_playlist_duration(self, playlist_url: str, headers: Optional[dict[str, str]] = None) -> float:
        if not (playlist_url or "").startswith("http"):
            return 0.0
        try:
            with httpx.Client(
                follow_redirects=True,
                timeout=httpx.Timeout(8.0, connect=4.0),
                trust_env=True,
                headers=headers or {"User-Agent": BROWSER_UA},
            ) as client:
                resp = client.get(playlist_url)
            if resp.status_code != 200 or "#EXTINF:" not in (resp.text or ""):
                return 0.0
            return sum(float(x) for x in re.findall(r"#EXTINF:([0-9.]+)", resp.text))
        except Exception:
            return 0.0

    def _download_hls_with_ffmpeg(
        self,
        m3u8_url: str,
        dest_file: Path,
        headers: Optional[dict[str, str]] = None,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
        vkey: str = "generic",
    ) -> Path:
        """Download an unencrypted HLS (.m3u8) stream (video + audio) directly via FFmpeg."""
        ffmpeg, _ = self.resolver.require_ffmpeg()
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        part_file = dest_file.with_name(dest_file.name + ".part")
        part_file.unlink(missing_ok=True)

        req_headers: dict[str, str] = dict(headers or {})
        if not any(k.lower() == "cookie" for k in req_headers):
            ck_dict = cookies_netscape_to_dict(self.vault.get(vkey).get("cookies_netscape") or "")
            if ck_dict:
                req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in ck_dict.items())

        video_url, audio_url = resolve_hls_master_streams(
            m3u8_url,
            headers=req_headers,
            prefer_sdr=self.settings.prefer_sdr,
        )
        total_duration = self._probe_hls_playlist_duration(video_url, req_headers)

        hdr_blob = "".join(f"{k}: {v}\r\n" for k, v in req_headers.items() if v)
        cmd = [str(ffmpeg), "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-progress", "pipe:1"]
        if hdr_blob:
            cmd.extend(["-headers", hdr_blob])
        cmd.extend(["-i", video_url])
        if audio_url and audio_url != video_url:
            if hdr_blob:
                cmd.extend(["-headers", hdr_blob])
            cmd.extend(["-i", audio_url, "-map", "0:v:0", "-map", "1:a:0"])
        else:
            cmd.extend(["-map", "0:v:0", "-map", "0:a:0?"])
        cmd.extend(
            [
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(part_file),
            ]
        )

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.resolver.subprocess_env(),
        )
        stderr_lines: list[str] = []

        def _drain() -> None:
            if proc.stderr:
                for ln in proc.stderr:
                    s = ln.strip()
                    if s:
                        stderr_lines.append(s)
                        if len(stderr_lines) > 30:
                            stderr_lines.pop(0)

        total_timeout = float(self.settings.download_timeout_seconds or 1800)
        stall_timeout = float(self.settings.stall_timeout_seconds or 180)
        start_ts = time.monotonic()
        deadline = start_ts + total_timeout
        last_progress_ts = [start_ts]
        last_bytes = [-1]
        abort_reason: list[Optional[str]] = [None]
        stop_watch = threading.Event()

        def _watchdog() -> None:
            while not stop_watch.wait(0.5):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                if cancel_event and cancel_event.is_set():
                    abort_reason[0] = "cancel"
                elif now > deadline:
                    abort_reason[0] = f"Превышен таймаут загрузки HLS ({int(total_timeout)} с)"
                elif (now - last_progress_ts[0]) > stall_timeout:
                    abort_reason[0] = f"Загрузка HLS зависла без прогресса ({int(stall_timeout)} с)"
                if abort_reason[0]:
                    try:
                        proc.terminate()
                        proc.wait(timeout=4)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    return

        watch_thread = threading.Thread(target=_watchdog, daemon=True)
        watch_thread.start()
        t = threading.Thread(target=_drain, daemon=True)
        t.start()
        try:
            if proc.stdout:
                last_mb = 0.0
                for raw in proc.stdout:
                    if cancel_event and cancel_event.is_set():
                        abort_reason[0] = "cancel"
                        proc.terminate()
                        proc.wait(timeout=10)
                        part_file.unlink(missing_ok=True)
                        raise InterruptedError("Загрузка HLS остановлена пользователем")
                    if raw.startswith("total_size="):
                        try:
                            cur_bytes = int(raw.split("=", 1)[1].strip())
                            if cur_bytes > last_bytes[0]:
                                last_bytes[0] = cur_bytes
                                last_progress_ts[0] = time.monotonic()
                            last_mb = cur_bytes / (1024 * 1024)
                            if progress_cb and total_duration <= 0:
                                progress_cb(50.0, f"Скачивание HLS (FFmpeg): {last_mb:.1f} МБ")
                        except ValueError:
                            pass
                    elif (raw.startswith("out_time_us=") or raw.startswith("out_time_ms=")) and total_duration > 0 and progress_cb:
                        try:
                            sec = float(raw.split("=", 1)[1].strip()) / 1_000_000.0
                            pct = min(99.0, max(1.0, (sec / total_duration) * 99.0))
                            size_note = f" · {last_mb:.1f} МБ" if last_mb > 0 else ""
                            progress_cb(pct, f"Скачивание HLS: {pct:.0f}%{size_note}")
                        except ValueError:
                            pass
            rc = proc.wait()
            t.join(timeout=5)
        except BaseException:
            stop_watch.set()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            t.join(timeout=2)
            part_file.unlink(missing_ok=True)
            raise
        finally:
            stop_watch.set()
            watch_thread.join(timeout=2)

        if abort_reason[0] == "cancel":
            part_file.unlink(missing_ok=True)
            raise InterruptedError("Загрузка HLS остановлена пользователем")
        if abort_reason[0]:
            part_file.unlink(missing_ok=True)
            raise ProviderError(abort_reason[0])

        if rc != 0 or not part_file.is_file() or part_file.stat().st_size <= 1024:
            part_file.unlink(missing_ok=True)
            err = " | ".join(stderr_lines[-5:]) or f"код {rc}"
            raise ProviderError(f"Ошибка загрузки HLS через FFmpeg: {err}")
        part_file.replace(dest_file)
        if progress_cb:
            progress_cb(100.0, f"Скачано (HLS): {dest_file.name}")
        return dest_file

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

        total_timeout = float(self.settings.download_timeout_seconds or 1800)
        stall_timeout = float(self.settings.stall_timeout_seconds or 180)
        start_ts = time.monotonic()
        deadline = start_ts + total_timeout
        last_bytes = [-1]
        last_progress_ts = [start_ts]

        def _hook(d: dict[str, Any]) -> None:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Загрузка остановлена пользователем")
            now = time.monotonic()
            if now > deadline:
                raise ProviderError(f"Превышен таймаут загрузки yt-dlp ({int(total_timeout)} с)")
            st = d.get("status")
            if st == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                dl = int(d.get("downloaded_bytes") or 0)
                if dl > last_bytes[0]:
                    last_bytes[0] = dl
                    last_progress_ts[0] = now
                elif (now - last_progress_ts[0]) > stall_timeout:
                    raise ProviderError(f"Загрузка yt-dlp зависла без данных ({int(stall_timeout)} с)")
                if not progress_cb:
                    return
                pct = (dl / total * 95.0) if total else 50.0
                spd = d.get("speed")
                spd_txt = f" · {spd / (1024**2):.1f} МБ/с" if spd else ""
                progress_cb(min(95.0, pct), f"Скачивание (видео+звук): {pct:.0f}%{spd_txt}")
            elif st == "finished":
                last_progress_ts[0] = now
                if progress_cb:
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
            "socket_timeout": max(5, min(60, int(stall_timeout))),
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
            if ".m3u8" in url.lower():
                return self._download_hls_with_ffmpeg(url, dest_file, extra_headers, progress_cb, cancel_event, vkey=vkey)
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
            return download_direct_http(
                url,
                dest_file,
                item.headers,
                cookies,
                progress_cb,
                cancel_event,
                timeout_seconds=int(self.settings.download_timeout_seconds or 1800),
                stall_timeout_seconds=int(self.settings.stall_timeout_seconds or 180),
            )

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
                return download_direct_http(
                    media_url,
                    dest_file,
                    hdrs,
                    cookies,
                    progress_cb,
                    cancel_event,
                    timeout_seconds=int(self.settings.download_timeout_seconds or 1800),
                    stall_timeout_seconds=int(self.settings.stall_timeout_seconds or 180),
                )
            return self.download_with_ytdlp(media_url, dest_file, vkey=vkey, progress_cb=progress_cb, cancel_event=cancel_event, extra_headers=hdrs)
