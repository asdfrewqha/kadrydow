"""RuTracker torrent provider (cookies/login -> .torrent video check -> aria2c OR native libtorrent + DVD VOB concat)."""
from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from app.config import DATA_DIR, TORRENTS_DIR, has_libtorrent, normalize_runtime_path, sanitize_filename
from app.models import TaskRecord
from app.providers.base import (
    DownloadProvider,
    ProgressCb,
    ProviderAuthError,
    ProviderError,
    ProviderNonVideoError,
    ResolvedMediaItem,
)
from app.providers.bencode import extract_torrent_metadata, inspect_torrent_files
from app.security import cookies_netscape_to_dict, httpx_jar_to_netscape

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ARIA_PCT_RE = re.compile(r"\((\d{1,3})%\)")
ARIA_SPD_RE = re.compile(r"DL:([0-9.]+[KMG]?i?B)")


def _extract_topic_id(task: TaskRecord, required: bool = False) -> str:
    if task.source_id and task.source_id.isdigit():
        return task.source_id
    m = re.search(r"[?&]t=(\d+)", task.source_url or "")
    if m:
        return m.group(1)
    if required:
        raise ProviderError("Не удалось определить ID раздачи RuTracker", retryable=False)
    return ""


def _natural_sort_key(path: Path) -> list[Any]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name.lower())]


def _is_cloudflare_challenge(resp: httpx.Response) -> bool:
    if str(resp.headers.get("cf-mitigated") or "").lower() == "challenge":
        return True
    if resp.status_code in (403, 503):
        low = (resp.text or "")[:3000].lower()
        if any(m in low for m in ("just a moment...", "cf-turnstile", "enable javascript and cookies to continue")):
            return True
    return False


def _format_gateway_error(status_code: int, url: str) -> ProviderError:
    return ProviderError(
        f"Сервер или VPN/прокси вернул HTTP {status_code} при обращении к {url}. "
        "Проверьте стабильность VPN/прокси и повторите.",
        retryable=True,
    )


class RuTrackerProvider(DownloadProvider):
    name = "rutracker"

    def _user_agent(self) -> str:
        return str(self.vault.get("rutracker").get("user_agent") or CHROME_UA)

    def _find_local_torrent(
        self,
        task: TaskRecord,
        topic_id: str,
        torrents_dir: Optional[Path] = None,
    ) -> Optional[Path]:
        """Look for a user-supplied .torrent file on Disk 1 or data/torrents/ before hitting the network."""
        search_dirs: list[Path] = [torrents_dir if torrents_dir is not None else TORRENTS_DIR]
        d1_str = normalize_runtime_path(self.settings.disk1_path)
        if d1_str:
            search_dirs.append(Path(d1_str))

        exact_names = [f"{task.item_id}.torrent", f"{task.certificate_number}.torrent"]
        if task.source_id:
            exact_names.append(f"{task.source_id}.torrent")
        if topic_id:
            exact_names.extend(
                [
                    f"{topic_id}.torrent",
                    f"[rutracker.org].t{topic_id}.torrent",
                    f"t{topic_id}.torrent",
                ]
            )

        for directory in search_dirs:
            if not directory.is_dir():
                continue
            for name in exact_names:
                cand = directory / name
                if cand.is_file() and cand.stat().st_size > 20:
                    return cand
            if topic_id:
                for cand in directory.glob("*.torrent"):
                    low = cand.name.lower()
                    if (
                        f".t{topic_id}.torrent" in low
                        or f"_t{topic_id}.torrent" in low
                        or f"_{topic_id}.torrent" in low
                        or low.startswith(f"{topic_id}.")
                        or low == f"t{topic_id}.torrent"
                    ) and cand.stat().st_size > 20:
                        return cand
                # Fallback: inspect bencoded comment/publisher-url inside .torrent (e.g. CHARADE.torrent)
                for cand in directory.glob("*.torrent"):
                    try:
                        if cand.stat().st_size > 20:
                            meta = extract_torrent_metadata(cand.read_bytes(), cand.name)
                            if meta.get("topic_id") == topic_id:
                                return cand
                    except OSError:
                        continue
        return None

    def has_local_torrent(self, task: TaskRecord, torrents_dir: Optional[Path] = None) -> bool:
        """Return True if a local .torrent file matching this task is already present."""
        topic_id = _extract_topic_id(task, required=False)
        return self._find_local_torrent(task, topic_id, torrents_dir=torrents_dir) is not None

    def _get_session_cookies(self) -> dict[str, str]:
        creds = self.vault.get("rutracker")
        return cookies_netscape_to_dict(creds.get("cookies_netscape") or "")

    def _has_bb_session(self, cookies: dict[str, str]) -> bool:
        val = (cookies.get("bb_session") or "").strip()
        return bool(val and val.lower() != "deleted")

    async def login_with_password(self, username: str, password: str, base_url: str = "") -> dict[str, Any]:
        """Log in to RuTracker using proper CP1251 form encoding and save verified cookies."""
        base = (base_url or self.settings.rutracker_base_url).rstrip("/")
        login_url = f"{base}/forum/login.php"
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=25.0,
            trust_env=True,
            headers={"User-Agent": self._user_agent(), "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"},
        ) as client:
            try:
                init_resp = await client.get(login_url)
            except (httpx.ProxyError, httpx.ConnectError, httpx.ReadTimeout) as exc:
                raise ProviderError(
                    f"Сетевая ошибка VPN/прокси при подключении к {login_url}: {exc}",
                    retryable=True,
                ) from exc

            if _is_cloudflare_challenge(init_resp):
                raise ProviderAuthError(
                    "RuTracker включил защиту Cloudflare Turnstile (403) — прямой вход по паролю без браузера заблокирован. "
                    "Нажмите «🌐 1. Открыть окно входа» и войдите вручную в открывшемся окне (либо загрузите .torrent файлы)."
                )
            if init_resp.status_code >= 500:
                raise _format_gateway_error(init_resp.status_code, login_url)

            init_low = init_resp.text.lower()
            if "cap_sid" in init_low or "cap_code_" in init_low:
                raise ProviderAuthError(
                    "RuTracker запросил капчу при входе. Нажмите «🌐 1. Открыть окно входа» выше — "
                    "войдите один раз в открывшемся окне, и Cookies сохранятся автоматически."
                )

            encoded_body = urlencode(
                {
                    "login_username": username,
                    "login_password": password,
                    "login": "Вход",
                },
                encoding="cp1251",
                errors="replace",
            ).encode("ascii")

            try:
                resp = await client.post(
                    login_url,
                    content=encoded_body,
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Referer": login_url,
                        "Origin": base,
                    },
                )
            except (httpx.ProxyError, httpx.ConnectError, httpx.ReadTimeout) as exc:
                raise ProviderError(
                    f"Сетевая ошибка VPN/прокси при отправке логина на {login_url}: {exc}",
                    retryable=True,
                ) from exc

            if _is_cloudflare_challenge(resp):
                raise ProviderAuthError(
                    "RuTracker включил защиту Cloudflare Turnstile (403) — прямой вход по паролю без браузера заблокирован. "
                    "Нажмите «🌐 1. Открыть окно входа» и войдите вручную в открывшемся окне (либо загрузите .torrent файлы)."
                )
            if resp.status_code >= 500:
                raise _format_gateway_error(resp.status_code, login_url)

            resp_low = resp.text.lower()
            if "cap_sid" in resp_low or "cap_code_" in resp_low or "g-recaptcha" in resp_low:
                raise ProviderAuthError(
                    "RuTracker запросил капчу при входе. Нажмите «🌐 1. Открыть окно входа» выше — "
                    "войдите один раз в открывшемся окне, и Cookies сохранятся автоматически."
                )

            netscape_text, count = httpx_jar_to_netscape(client.cookies.jar, "rutracker")
            cookie_dict = cookies_netscape_to_dict(netscape_text)
            if not self._has_bb_session(cookie_dict):
                raise ProviderAuthError(
                    "RuTracker не принял логин/пароль (сессия bb_session не получена). "
                    "Проверьте данные или войдите через «🌐 Открыть окно входа»."
                )

            self.vault.update(
                "rutracker",
                username=username,
                password=password,
                login_url=login_url,
                cookies_netscape=netscape_text,
            )
            return {
                "ok": True,
                "cookie_count": count,
                "message": f"Вход на RuTracker выполнен! Сохранено cookies: {count} шт.",
            }

    async def _login_if_needed(self) -> dict[str, str]:
        cookies = self._get_session_cookies()
        if self._has_bb_session(cookies):
            return cookies
        creds = self.vault.get("rutracker")
        username = creds.get("username") or ""
        password = creds.get("password") or ""
        if not username or not password:
            raise ProviderAuthError(
                "RuTracker не авторизован. Нажмите «🌐 Открыть окно входа» или введите логин/пароль."
            )
        await self.login_with_password(username, password)
        return self._get_session_cookies()

    async def resolve(self, task: TaskRecord) -> list[ResolvedMediaItem]:
        topic_id = _extract_topic_id(task, required=False)

        # 1. Local .torrent file pickup (no HTTP request needed!)
        local_torrent = self._find_local_torrent(task, topic_id)
        if local_torrent is not None:
            data = local_torrent.read_bytes()
        elif not topic_id:
            raise ProviderError(
                "Не удалось определить ID раздачи RuTracker и локальный .torrent не найден",
                retryable=False,
            )
        else:
            cookies = await self._login_if_needed()
            base = self.settings.rutracker_base_url.rstrip("/")
            dl_url = f"{base}/forum/dl.php?t={topic_id}"
            ua = self._user_agent()

            async def _fetch_torrent(ck: dict[str, str]) -> httpx.Response:
                async with httpx.AsyncClient(follow_redirects=True, timeout=30.0, trust_env=True, cookies=ck) as client:
                    try:
                        return await client.get(
                            dl_url,
                            headers={"Referer": f"{base}/forum/viewtopic.php?t={topic_id}", "User-Agent": ua},
                        )
                    except (httpx.ProxyError, httpx.ConnectError, httpx.ReadTimeout) as exc:
                        raise ProviderError(
                            f"Сетевая ошибка VPN/прокси при скачивании .torrent ({dl_url}): {exc}",
                            retryable=True,
                        ) from exc

            resp = await _fetch_torrent(cookies)
            if _is_cloudflare_challenge(resp):
                raise ProviderAuthError(
                    "Cloudflare заблокировал автоматическое скачивание .torrent (403 Challenge). "
                    "Откройте «Настроить» → «🌐 1. Открыть окно входа» для обновления сессии в браузере, "
                    "либо загрузите файлы [rutracker.org].t*.torrent кнопкой «🧲 Загрузить .torrent»."
                )
            if resp.status_code >= 500:
                raise _format_gateway_error(resp.status_code, dl_url)

            data = resp.content
            expired = resp.status_code in (401, 403) or (not data or not data.startswith(b"d"))
            if expired:
                creds = self.vault.get("rutracker")
                if creds.get("username") and creds.get("password"):
                    self.vault.update("rutracker", cookies_netscape="")
                    await self.login_with_password(creds["username"], creds["password"])
                    resp = await _fetch_torrent(self._get_session_cookies())
                    if _is_cloudflare_challenge(resp):
                        raise ProviderAuthError(
                            "Cloudflare заблокировал автоматическое скачивание .torrent (403 Challenge). "
                            "Обновите вход через «🌐 1. Открыть окно входа» или загрузите .torrent файлы."
                        )
                    if resp.status_code >= 500:
                        raise _format_gateway_error(resp.status_code, dl_url)
                    data = resp.content

            if resp.status_code in (401, 403):
                raise ProviderAuthError("Сессия RuTracker истекла. Обновите вход через «🌐 1. Открыть окно входа».")
            if not data or not data.startswith(b"d"):
                text = data[:2000].decode("utf-8", errors="ignore").lower()
                if "login" in text or "captcha" in text:
                    raise ProviderAuthError("RuTracker требует повторного входа/Cookies.")
                raise ProviderError("RuTracker не вернул корректный .torrent файл (возможно, раздача удалена).", retryable=False)

        info = inspect_torrent_files(data)
        if not info["has_video"]:
            raise ProviderNonVideoError(
                f"В раздаче RuTracker нет видеофайлов (найдено аудиофайлов: {info['audio_only_count']})."
            )

        if info["is_dvd"]:
            indices = [v.index for v in info["dvd_main_group"]]
            return [
                ResolvedMediaItem(
                    item_id=task.item_id,
                    title=task.title,
                    ext=".mkv",
                    torrent_bytes=data,
                    torrent_file_indices=indices,
                    is_dvd_vob_set=True,
                    meta={"topic_id": topic_id, "torrent_name": info["name"]},
                )
            ]

        if info["is_series"] and self.settings.auto_expand_series and not task.episode:
            items: list[ResolvedMediaItem] = []
            for idx, v in enumerate(info["regular_videos"], start=1):
                snum = v.season or 1
                enum = v.episode or idx
                ep_id = f"{task.certificate_number}_s{snum:02d}e{enum:02d}"
                items.append(
                    ResolvedMediaItem(
                        item_id=ep_id,
                        title=f"{task.title} — S{snum:02d}E{enum:02d}",
                        season=snum,
                        episode=enum,
                        ext=v.ext or ".mkv",
                        torrent_bytes=data,
                        torrent_file_indices=[v.index],
                        meta={"topic_id": topic_id, "torrent_path": v.path},
                    )
                )
            return items

        regular = info["regular_videos"]
        target = max(regular, key=lambda x: x.size) if regular else info["video_files"][0]
        return [
            ResolvedMediaItem(
                item_id=task.item_id,
                title=task.title,
                season=task.season,
                episode=task.episode,
                ext=target.ext or ".mkv",
                torrent_bytes=data,
                torrent_file_indices=[target.index],
                meta={"topic_id": topic_id, "torrent_path": target.path},
            )
        ]

    def _probe_dvd_remux_audio_args(self, first_vob: Path) -> Optional[list[str]]:
        """Dry-run first non-zero 16 MB of VTS_XX_1.VOB via pipe:0 to pick Matroska-compatible audio args."""
        ffmpeg, _ = self.resolver.require_ffmpeg()
        env = self.resolver.subprocess_env()
        sample = b""
        try:
            with first_vob.open("rb") as fh:
                for _ in range(256):
                    block = fh.read(1024 * 1024)
                    if not block:
                        break
                    if block.strip(b"\x00"):
                        sample = block + fh.read(15 * 1024 * 1024)
                        break
        except OSError:
            return None
        if not sample:
            return None

        for audio_args in (["-c:a", "copy"], ["-c:a", "ac3", "-b:a", "192k"]):
            cmd = [
                str(ffmpeg),
                "-hide_banner",
                "-nostdin",
                "-y",
                "-fflags",
                "+genpts",
                "-probesize",
                "16M",
                "-analyzeduration",
                "16M",
                "-f",
                "mpeg",
                "-i",
                "pipe:0",
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c:v",
                "copy",
                *audio_args,
                "-avoid_negative_ts",
                "make_zero",
                "-f",
                "matroska",
                os.devnull,
            ]
            try:
                proc = subprocess.run(cmd, input=sample, capture_output=True, env=env, timeout=30)
                if proc.returncode == 0:
                    return audio_args
            except Exception:
                continue
        return None

    def _detect_dvd_feature_dar(self, sorted_vobs: list[Path]) -> Optional[str]:
        """Probe a middle DVD VOB to avoid freezing a 4:3 color-bars intro DAR onto a 16:9 feature."""
        import json as _json

        if not sorted_vobs:
            return None
        _, ffprobe = self.resolver.require_ffmpeg()
        env = self.resolver.subprocess_env()
        mid_vob = sorted_vobs[len(sorted_vobs) // 2]
        try:
            proc = subprocess.run(
                [
                    str(ffprobe),
                    "-v",
                    "error",
                    "-probesize",
                    "20M",
                    "-analyzeduration",
                    "20M",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=display_aspect_ratio",
                    "-of",
                    "json",
                    str(mid_vob),
                ],
                capture_output=True,
                env=env,
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout:
                data = _json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
                streams = data.get("streams") or []
                dar = str((streams[0].get("display_aspect_ratio") if streams else "") or "").strip()
                if re.fullmatch(r"\d+:\d+", dar) and dar != "0:1":
                    return dar
        except Exception:
            pass

        try:
            proc_f = subprocess.run(
                [
                    str(ffprobe),
                    "-v",
                    "error",
                    "-probesize",
                    "20M",
                    "-analyzeduration",
                    "20M",
                    "-select_streams",
                    "v:0",
                    "-read_intervals",
                    "%+#1",
                    "-show_frames",
                    "-show_entries",
                    "frame=sample_aspect_ratio,width,height",
                    "-of",
                    "json",
                    str(mid_vob),
                ],
                capture_output=True,
                env=env,
                timeout=30,
            )
            if proc_f.returncode == 0 and proc_f.stdout:
                data = _json.loads(proc_f.stdout.decode("utf-8", errors="replace") or "{}")
                frames = data.get("frames") or []
                if frames:
                    fr = frames[0]
                    sar = str(fr.get("sample_aspect_ratio") or "").strip()
                    w = int(fr.get("width") or 0)
                    h = int(fr.get("height") or 0)
                    m = re.fullmatch(r"(\d+):(\d+)", sar)
                    if m and w > 0 and h > 0 and int(m.group(2)) > 0:
                        ratio = (w * int(m.group(1))) / (h * int(m.group(2)))
                        if abs(ratio - 16 / 9) < 0.12:
                            return "16:9"
                        if abs(ratio - 4 / 3) < 0.08:
                            return "4:3"
                        return f"{round(ratio * 100)}:100"
        except Exception:
            pass
        return None

    def _concat_dvd_vobs(
        self,
        vob_paths: list[Path],
        out_mkv: Path,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
        force_consume: Optional[bool] = None,
    ) -> Path:
        ffmpeg, _ = self.resolver.require_ffmpeg()
        sorted_vobs = sorted(vob_paths, key=_natural_sort_key)
        env = self.resolver.subprocess_env()

        total_bytes = sum(p.stat().st_size for p in sorted_vobs if p.is_file())
        try:
            free_bytes = shutil.disk_usage(out_mkv.parent).free
        except OSError:
            free_bytes = total_bytes * 3
        consume_inputs = (
            force_consume
            if force_consume is not None
            else (free_bytes < total_bytes + 512 * 1024 * 1024)
        )

        # Primary Path: Streaming pipe:0 MPEG-PS -> Matroska (.mkv) remux
        audio_args = self._probe_dvd_remux_audio_args(sorted_vobs[0])
        if audio_args is not None:
            feature_dar = self._detect_dvd_feature_dar(sorted_vobs)
            temp_mkv = out_mkv.with_suffix(".mkv.part")
            temp_mkv.unlink(missing_ok=True)
            cmd_mkv = [
                str(ffmpeg),
                "-hide_banner",
                "-y",
                "-fflags",
                "+genpts",
                "-probesize",
                "50M",
                "-analyzeduration",
                "50M",
                "-f",
                "mpeg",
                "-i",
                "pipe:0",
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c:v",
                "copy",
                *audio_args,
                "-avoid_negative_ts",
                "make_zero",
                *(["-aspect", feature_dar] if feature_dar else []),
                "-f",
                "matroska",
                str(temp_mkv),
            ]
            proc = subprocess.Popen(
                cmd_mkv,
                stdin=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            stderr_tail: list[str] = []

            def _drain_stderr() -> None:
                if proc.stderr is None:
                    return
                try:
                    for raw_line in proc.stderr:
                        ln = raw_line.decode("utf-8", errors="replace").strip()
                        if ln:
                            stderr_tail.append(ln)
                            if len(stderr_tail) > 40:
                                stderr_tail.pop(0)
                except Exception:
                    pass

            stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
            stderr_thread.start()

            pipe_broken = False
            try:
                assert proc.stdin is not None
                for idx, vp in enumerate(sorted_vobs, start=1):
                    with vp.open("rb") as src:
                        while True:
                            if cancel_event and cancel_event.is_set():
                                proc.terminate()
                                try:
                                    proc.wait(timeout=10)
                                except subprocess.TimeoutExpired:
                                    proc.kill()
                                temp_mkv.unlink(missing_ok=True)
                                raise InterruptedError("Склейка DVD VOB остановлена пользователем")
                            chunk = src.read(4 * 1024 * 1024)
                            if not chunk:
                                break
                            try:
                                proc.stdin.write(chunk)
                            except (BrokenPipeError, OSError):
                                pipe_broken = True
                                break
                    if pipe_broken:
                        break
                    if progress_cb:
                        pct = 98.0 + 1.8 * (idx / len(sorted_vobs))
                        progress_cb(min(99.8, pct), f"Склейка DVD VOB в MKV ({idx}/{len(sorted_vobs)})...")
                    if consume_inputs and proc.poll() is None and temp_mkv.is_file():
                        if temp_mkv.stat().st_size > 65536 or total_bytes <= 65536:
                            vp.unlink(missing_ok=True)
                try:
                    proc.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
                rc = proc.wait(timeout=600)
                stderr_thread.join(timeout=5)
            except InterruptedError:
                stderr_thread.join(timeout=2)
                raise
            except BaseException:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                stderr_thread.join(timeout=2)
                temp_mkv.unlink(missing_ok=True)
                raise

            if rc == 0 and not pipe_broken and temp_mkv.is_file() and temp_mkv.stat().st_size > 0:
                temp_mkv.replace(out_mkv)
                if consume_inputs:
                    for vp in sorted_vobs:
                        vp.unlink(missing_ok=True)
                return out_mkv

            temp_mkv.unlink(missing_ok=True)
            err_msg = " ".join(stderr_tail[-5:]) or f"код {rc}"
            if not all(p.is_file() for p in sorted_vobs):
                raise ProviderError(f"Ошибка склейки DVD VOB: {err_msg}")

        # Fallback Path: Incremental in-place .vob merge (peak extra space <= 1 VOB)
        out_vob = out_mkv.with_suffix(".vob")
        temp_vob = out_mkv.with_suffix(".vob.part")
        temp_vob.unlink(missing_ok=True)
        try:
            if consume_inputs:
                sorted_vobs[0].replace(temp_vob)
                with temp_vob.open("ab") as dst:
                    for idx, vp in enumerate(sorted_vobs[1:], start=2):
                        with vp.open("rb") as src:
                            shutil.copyfileobj(src, dst, length=8 * 1024 * 1024)
                        dst.flush()
                        vp.unlink(missing_ok=True)
                        if progress_cb:
                            pct = 98.0 + 1.8 * (idx / len(sorted_vobs))
                            progress_cb(min(99.8, pct), f"Объединение DVD VOB ({idx}/{len(sorted_vobs)})...")
            else:
                with temp_vob.open("wb") as dst:
                    for idx, vp in enumerate(sorted_vobs, start=1):
                        with vp.open("rb") as src:
                            shutil.copyfileobj(src, dst, length=8 * 1024 * 1024)
                        if progress_cb:
                            pct = 98.0 + 1.8 * (idx / len(sorted_vobs))
                            progress_cb(min(99.8, pct), f"Объединение DVD VOB ({idx}/{len(sorted_vobs)})...")
            if temp_vob.is_file() and temp_vob.stat().st_size > 0:
                temp_vob.replace(out_vob)
                return out_vob
        except OSError as exc:
            temp_vob.unlink(missing_ok=True)
            if exc.errno == errno.ENOSPC:
                raise ProviderError(
                    "Недостаточно свободного места на Диске 1 для сборки DVD. "
                    "Освободите место или выберите другой диск в Шаге 1.",
                    retryable=False,
                ) from exc
            raise ProviderError(f"Ошибка склейки DVD VOB: {exc}") from exc

        temp_vob.unlink(missing_ok=True)
        raise ProviderError("Ошибка склейки DVD VOB: выходной файл не создан")

    def _download_with_aria2c(
        self,
        aria2c: Path,
        torrent_file: Path,
        dl_dir: Path,
        file_indices: list[int],
        progress_cb: ProgressCb,
        cancel_event: Optional[threading.Event],
    ) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(aria2c),
            "--seed-time=0",
            "--file-allocation=none",
            "--summary-interval=2",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--continue=true",
            "--enable-dht=true",
            "--dht-entry-point=router.bittorrent.com:6881",
            f"--dht-file-path={DATA_DIR / 'aria2_dht.dat'}",
            "--enable-peer-exchange=true",
            "--bt-enable-lpd=true",
            "--bt-max-peers=100",
            f"--dir={dl_dir}",
        ]
        if file_indices:
            cmd.append("--select-file=" + ",".join(str(i) for i in file_indices))
        cmd.append(str(torrent_file))

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.resolver.subprocess_env(),
        )
        last_lines: list[str] = []
        try:
            if proc.stdout:
                for raw in proc.stdout:
                    if cancel_event and cancel_event.is_set():
                        proc.terminate()
                        proc.wait(timeout=10)
                        raise InterruptedError("Загрузка торрента остановлена пользователем")
                    ln = raw.strip()
                    if ln:
                        last_lines.append(ln)
                        if len(last_lines) > 30:
                            last_lines.pop(0)
                    mpct = ARIA_PCT_RE.search(ln)
                    mspd = ARIA_SPD_RE.search(ln)
                    if mpct and progress_cb:
                        pct = float(mpct.group(1))
                        spd = f" · {mspd.group(1)}/с" if mspd else ""
                        progress_cb(min(98.0, pct), f"Торрент (aria2c): {pct:.0f}%{spd}")
            rc = proc.wait()
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            raise

        if rc != 0:
            raise ProviderError(f"aria2c завершился с кодом {rc}: {' | '.join(last_lines[-3:])}")

    def _download_with_libtorrent(
        self,
        torrent_bytes: bytes,
        dl_dir: Path,
        file_indices: list[int],
        progress_cb: ProgressCb,
        cancel_event: Optional[threading.Event],
    ) -> None:
        import libtorrent as lt  # type: ignore

        ses = lt.session()
        ses.apply_settings({"enable_dht": True, "enable_lsd": True, "enable_upnp": True, "enable_natpmp": True})
        ti = lt.torrent_info(lt.bdecode(torrent_bytes))
        if hasattr(lt, "add_torrent_params"):
            params = lt.add_torrent_params()
            params.ti = ti
            params.save_path = str(dl_dir)
            params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        else:
            params = {
                "ti": ti,
                "save_path": str(dl_dir),
                "storage_mode": lt.storage_mode_t.storage_mode_sparse,
            }
        handle = ses.add_torrent(params)
        # Apply per-file priorities (1-based indices -> 0-based)
        num_files = ti.num_files()
        if file_indices:
            wanted_zero = {i - 1 for i in file_indices if 1 <= i <= num_files}
            priorities = [4 if idx in wanted_zero else 0 for idx in range(num_files)]
            handle.prioritize_files(priorities)

        deadline = time.monotonic() + float(self.settings.download_timeout_seconds or 3600)
        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Загрузка торрента остановлена пользователем")
                if time.monotonic() > deadline:
                    raise ProviderError("Превышен таймаут скачивания торрента (libtorrent)")
                st = handle.status()
                pct = float(st.progress) * 100.0
                spd_mb = float(st.download_rate) / (1024 * 1024)
                if progress_cb:
                    progress_cb(min(98.0, pct), f"Торрент (libtorrent): {pct:.0f}% · {spd_mb:.1f} МБ/с (пиров: {st.num_peers})")
                if st.is_seeding or st.progress >= 1.0 or (st.total_wanted > 0 and st.total_wanted_done >= st.total_wanted):
                    break
                time.sleep(1.0)
        finally:
            try:
                ses.remove_torrent(handle)
            except Exception:
                pass

    def download_item(
        self,
        item: ResolvedMediaItem,
        dest_dir: Path,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        aria2c = self.resolver.aria2c
        use_lt = not aria2c and has_libtorrent()
        if not aria2c and not use_lt:
            raise ProviderError(
                "Торрент-движок не установлен. Нажмите «Установить компоненты» в шапке Web GUI или запустите установщик.",
                retryable=False,
            )
        if not item.torrent_bytes:
            raise ProviderError("Отсутствуют данные .torrent", retryable=False)

        dest_dir.mkdir(parents=True, exist_ok=True)
        # Clean up legacy orphaned temporary directories created by older versions
        for stale in dest_dir.glob("kadro_rt_*"):
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)

        work_path = dest_dir / f".kadro_dl_{sanitize_filename(item.item_id)}"
        dl_dir = work_path / "dl"

        try:
            t_info = inspect_torrent_files(item.torrent_bytes)
            wanted_set = set(item.torrent_file_indices or [])
            wanted_videos = (
                [v for v in t_info["video_files"] if v.index in wanted_set]
                if wanted_set
                else list(t_info["video_files"])
            )
            wanted_bytes = sum(v.size for v in wanted_videos)
        except Exception:
            wanted_bytes = 0

        if not dl_dir.exists():
            try:
                free_bytes = shutil.disk_usage(dest_dir).free
            except OSError:
                free_bytes = 0
            reserve_bytes = 1024 * 1024 * 1024 if item.is_dvd_vob_set else 256 * 1024 * 1024
            if free_bytes > 0 and wanted_bytes > 0 and free_bytes < wanted_bytes + reserve_bytes:
                raise ProviderError(
                    f"Недостаточно места на Диске 1 ({dest_dir}): свободно {free_bytes / (1024**3):.1f} ГБ, "
                    f"требуется ~{(wanted_bytes + reserve_bytes) / (1024**3):.1f} ГБ. "
                    "Освободите место или выберите другой диск в Шаге 1.",
                    retryable=False,
                )

        dl_dir.mkdir(parents=True, exist_ok=True)

        video_exts = {".vob", ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".webm"}
        existing_has_aria2 = any(dl_dir.rglob("*.aria2"))
        existing_video_bytes = sum(
            p.stat().st_size
            for p in dl_dir.rglob("*")
            if p.is_file() and p.suffix.lower() in video_exts and not p.name.lower().endswith("_0.vob")
        )
        already_downloaded = (
            not existing_has_aria2
            and wanted_bytes > 0
            and existing_video_bytes >= max(1024, int(wanted_bytes * 0.98))
        )

        if not already_downloaded:
            if aria2c:
                torrent_file = work_path / "source.torrent"
                torrent_file.write_bytes(item.torrent_bytes)
                self._download_with_aria2c(
                    aria2c, torrent_file, dl_dir, item.torrent_file_indices, progress_cb, cancel_event
                )
            else:
                self._download_with_libtorrent(
                    item.torrent_bytes, dl_dir, item.torrent_file_indices, progress_cb, cancel_event
                )

        files = [p for p in dl_dir.rglob("*") if p.is_file() and p.suffix.lower() not in (".aria2",)]
        if not files:
            raise ProviderError("Торрент загрузился, но видеофайлы не найдены")

        if item.is_dvd_vob_set:
            vobs = [p for p in files if p.suffix.lower() == ".vob" and not p.name.lower().endswith("_0.vob")]
            if not vobs:
                raise ProviderError("Не найдены основные VOB-файлы DVD")
            if progress_cb:
                progress_cb(98.0, "Склейка DVD VOB (видео + звук)...")
            out_mkv = dest_dir / f"{item.item_id}.mkv"
            out_file = self._concat_dvd_vobs(
                vobs, out_mkv, progress_cb=progress_cb, cancel_event=cancel_event
            )
            shutil.rmtree(work_path, ignore_errors=True)
            if progress_cb:
                progress_cb(100.0, f"Скачано и собрано: {out_file.name}")
            return out_file

        chosen = max(files, key=lambda p: p.stat().st_size)
        final_ext = chosen.suffix.lower() or item.ext or ".mkv"
        dest_file = dest_dir / f"{item.item_id}{final_ext}"
        dest_file.unlink(missing_ok=True)
        shutil.move(str(chosen), str(dest_file))
        shutil.rmtree(work_path, ignore_errors=True)
        if progress_cb:
            progress_cb(100.0, f"Скачано: {dest_file.name}")
        return dest_file
