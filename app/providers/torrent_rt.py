"""RuTracker torrent provider (cookies/login -> .torrent video check -> aria2c OR native libtorrent + DVD VOB concat)."""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

import httpx

from app.config import has_libtorrent
from app.models import TaskRecord
from app.providers.base import (
    DownloadProvider,
    ProgressCb,
    ProviderAuthError,
    ProviderError,
    ProviderNonVideoError,
    ResolvedMediaItem,
)
from app.providers.bencode import inspect_torrent_files
from app.security import cookies_netscape_to_dict, normalize_cookie_input

ARIA_PCT_RE = re.compile(r"\((\d{1,3})%\)")
ARIA_SPD_RE = re.compile(r"DL:([0-9.]+[KMG]?i?B)")


def _extract_topic_id(task: TaskRecord) -> str:
    if task.source_id and task.source_id.isdigit():
        return task.source_id
    m = re.search(r"[?&]t=(\d+)", task.source_url or "")
    if m:
        return m.group(1)
    raise ProviderError("Не удалось определить ID раздачи RuTracker", retryable=False)


class RuTrackerProvider(DownloadProvider):
    name = "rutracker"

    def _get_session_cookies(self) -> dict[str, str]:
        creds = self.vault.get("rutracker")
        return cookies_netscape_to_dict(creds.get("cookies_netscape") or "")

    async def _login_if_needed(self) -> dict[str, str]:
        cookies = self._get_session_cookies()
        if cookies:
            return cookies
        creds = self.vault.get("rutracker")
        username = creds.get("username") or ""
        password = creds.get("password") or ""
        if not username or not password:
            raise ProviderAuthError(
                "RuTracker не авторизован. Введите логин/пароль или подхватите Cookies из браузера."
            )
        base = self.settings.rutracker_base_url.rstrip("/")
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0, trust_env=True) as client:
            resp = await client.post(
                f"{base}/forum/login.php",
                data={
                    "login_username": username,
                    "login_password": password,
                    "login": "Вход",
                },
                headers={"User-Agent": "Mozilla/5.0 KadroPipeline/2.0"},
            )
            if "captcha" in resp.text.lower() or "cap_sid" in resp.text.lower():
                raise ProviderAuthError(
                    "RuTracker запросил капчу при входе. Войдите через браузер и нажмите «Подхватить Cookies»."
                )
            jar = dict(client.cookies)
            if not jar.get("bb_session"):
                raise ProviderAuthError("Неверный логин/пароль RuTracker или требуется вход через браузер.")
            raw_hdr = "; ".join(f"{k}={v}" for k, v in jar.items())
            self.vault.update("rutracker", cookies_netscape=normalize_cookie_input(raw_hdr, "rutracker.org"))
            return jar

    async def resolve(self, task: TaskRecord) -> list[ResolvedMediaItem]:
        topic_id = _extract_topic_id(task)
        cookies = await self._login_if_needed()
        base = self.settings.rutracker_base_url.rstrip("/")
        dl_url = f"{base}/forum/dl.php?t={topic_id}"
        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0, trust_env=True, cookies=cookies) as client:
            resp = await client.get(
                dl_url,
                headers={"Referer": f"{base}/forum/viewtopic.php?t={topic_id}", "User-Agent": "Mozilla/5.0 KadroPipeline/2.0"},
            )
            if resp.status_code in (401, 403):
                raise ProviderAuthError("Сессия RuTracker истекла. Обновите Cookies в настройках.")
            data = resp.content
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

    def _concat_dvd_vobs(self, vob_paths: list[Path], out_mkv: Path) -> Path:
        ffmpeg, _ = self.resolver.require_ffmpeg()
        sorted_vobs = sorted(vob_paths, key=lambda p: p.name.lower())
        concat_arg = "concat:" + "|".join(str(p) for p in sorted_vobs)
        temp_out = out_mkv.with_suffix(".mkv.part")
        cmd = [
            str(ffmpeg),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-i",
            concat_arg,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            str(temp_out),
        ]
        proc = subprocess.run(cmd, capture_output=True, env=self.resolver.subprocess_env(), timeout=1800)
        if proc.returncode != 0 or not temp_out.is_file():
            err = proc.stderr.decode(errors="replace")[-1000:]
            raise ProviderError(f"Ошибка склейки DVD VOB: {err}")
        temp_out.replace(out_mkv)
        return out_mkv

    def _download_with_aria2c(
        self,
        aria2c: Path,
        torrent_file: Path,
        dl_dir: Path,
        file_indices: list[int],
        progress_cb: ProgressCb,
        cancel_event: Optional[threading.Event],
    ) -> None:
        cmd = [
            str(aria2c),
            "--seed-time=0",
            "--file-allocation=none",
            "--summary-interval=2",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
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
        with tempfile.TemporaryDirectory(prefix="kadro_rt_", dir=str(dest_dir)) as work_tmp:
            work_path = Path(work_tmp)
            dl_dir = work_path / "dl"
            dl_dir.mkdir()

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
                return self._concat_dvd_vobs(vobs, out_mkv)

            chosen = max(files, key=lambda p: p.stat().st_size)
            final_ext = chosen.suffix.lower() or item.ext or ".mkv"
            dest_file = dest_dir / f"{item.item_id}{final_ext}"
            dest_file.unlink(missing_ok=True)
            shutil.move(str(chosen), str(dest_file))
            if progress_cb:
                progress_cb(100.0, f"Скачано: {dest_file.name}")
            return dest_file
