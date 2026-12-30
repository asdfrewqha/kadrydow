"""Async pipeline orchestrator: dedup -> Disk 1 (V+A) -> Disk 2 (480p 8fps AAC) -> Disk 3 (stills) -> clean Disk 1."""
from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional

from app.config import BinaryResolver, normalize_runtime_path
from app.db import PipelineDB
from app.media.disk_state import is_disk2_ready, is_disk3_ready
from app.media.probe import probe_media
from app.media.stills_extractor import extract_stills_to_disk3
from app.media.transcoder import transcode_to_disk2
from app.models import AppSettings, TaskRecord
from app.network import check_network_status
from app.providers.base import (
    DownloadProvider,
    ProviderAuthError,
    ProviderError,
    ProviderNonVideoError,
    ResolvedMediaItem,
)
from app.providers.kinopub import KinopubProvider
from app.providers.local_watch import find_existing_disk1_source
from app.providers.torrent_rt import RuTrackerProvider
from app.providers.web_hls import WebHlsProvider
from app.security import CredentialVault

EventBroadcast = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]


class PipelineWorker:
    def __init__(
        self,
        db: PipelineDB,
        vault: CredentialVault,
        broadcast_cb: Optional[EventBroadcast] = None,
    ):
        self.db = db
        self.vault = vault
        self._broadcast_cb = broadcast_cb
        self._running = False
        self._current_task_id: Optional[int] = None
        self._loop_task: Optional[asyncio.Task] = None
        self._cancel_event = threading.Event()
        self._last_progress_emit = 0.0
        self._last_vpn_reason = ""
        self._last_queue_alert = ""
        self._last_auth_error: Optional[tuple[str, str]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def current_task_id(self) -> Optional[int]:
        return self._current_task_id

    def state_dict(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "current_task_id": self._current_task_id,
            "counts": self.db.task_counts(),
            "vpn_alert": self._last_vpn_reason,
            "queue_alert": self._last_queue_alert,
        }

    async def _emit(self, payload: dict[str, Any]) -> None:
        if self._broadcast_cb:
            try:
                await self._broadcast_cb(payload)
            except Exception:
                pass

    def _emit_task_threadsafe(self, task: TaskRecord, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_progress_emit) < 0.25:
            return
        self._last_progress_emit = now
        if self._loop and self._broadcast_cb:
            asyncio.run_coroutine_threadsafe(
                self._emit({"type": "task_updated", "task": task.model_dump()}),
                self._loop,
            )

    def _make_provider(self, provider_name: str, settings: AppSettings, resolver: BinaryResolver) -> DownloadProvider:
        if provider_name == "kinopub":
            return KinopubProvider(settings, self.vault, resolver)
        if provider_name == "rutracker":
            return RuTrackerProvider(settings, self.vault, resolver)
        return WebHlsProvider(settings, self.vault, resolver)

    async def start(self) -> None:
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._cancel_event.clear()
        self._running = True
        self._last_vpn_reason = ""
        self._last_queue_alert = ""
        self._last_auth_error = None
        await self._emit({"type": "queue_state", "state": self.state_dict()})
        self._loop_task = asyncio.create_task(self._run_loop())

    async def pause(self) -> None:
        self._running = False
        self._cancel_event.set()
        if self._loop_task and not self._loop_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._loop_task), timeout=5.0)
            except asyncio.TimeoutError:
                pass
        await self._emit({"type": "queue_state", "state": self.state_dict()})

    def _provider_auth_sig(self, provider: str) -> tuple[bool, bool, int]:
        summary = self.vault.summary(provider)
        has_api = bool(summary.get("has_api_token") or summary.get("torznab_url"))
        return (has_api, bool(summary.get("has_cookies")), int(summary.get("cookie_count") or 0))

    async def _run_loop(self) -> None:
        # provider -> (vault_sig_at_failure, error_reason)
        blocked_auth: dict[str, tuple[tuple[bool, bool, int], str]] = {}
        try:
            while self._running:
                settings = self.db.get_settings()
                task = self.db.next_queued_task()
                if not task:
                    self._running = False
                    break

                # Optional VPN guard before starting next download
                if settings.vpn_require_active:
                    net = await check_network_status(settings)
                    if not net.vpn_ok:
                        self._last_vpn_reason = net.reason or "VPN не активен — очередь поставлена на паузу"
                        self._running = False
                        await self._emit({"type": "vpn_alert", "reason": self._last_vpn_reason, "network": net.model_dump()})
                        break
                    self._last_vpn_reason = ""

                resolver = BinaryResolver(settings)

                # If this provider already failed auth in this run (and creds didn't change),
                # fast-fail unworkable tasks so the queue NEVER stalls and finishes with queued == 0.
                if task.provider in blocked_auth:
                    saved_sig, saved_reason = blocked_auth[task.provider]
                    if self._provider_auth_sig(task.provider) != saved_sig:
                        del blocked_auth[task.provider]
                    else:
                        disk1_str = normalize_runtime_path(settings.disk1_path)
                        disk2_p = Path(normalize_runtime_path(settings.disk2_path)) / f"{task.item_id}.mp4"
                        disk3_p = Path(normalize_runtime_path(settings.disk3_path)) / task.item_id
                        can_run_without_auth = (
                            (not settings.overwrite_existing and is_disk2_ready(disk2_p) and is_disk3_ready(disk3_p))
                            or (find_existing_disk1_source(disk1_str, task.item_id) is not None)
                            or (task.source_url or "").strip().lower().startswith("magnet:?")
                            or (
                                task.provider == "rutracker"
                                and RuTrackerProvider(settings, self.vault, resolver).has_local_torrent(task)
                            )
                        )
                        if not can_run_without_auth:
                            self._fail_task(
                                task,
                                f"Пропущено (нет доступа к «{task.provider}»): {saved_reason}",
                            )
                            await self._emit({"type": "queue_state", "state": self.state_dict()})
                            continue

                self._current_task_id = task.id
                self._last_auth_error = None
                await self._emit({"type": "queue_state", "state": self.state_dict()})
                try:
                    await self.process_single_task(task.id, settings=settings, resolver_override=resolver)
                    if self._last_auth_error:
                        bad_prov, bad_msg = self._last_auth_error
                        self._last_auth_error = None
                        blocked_auth[bad_prov] = (self._provider_auth_sig(bad_prov), bad_msg)
                        self._last_queue_alert = (
                            f"Площадка «{bad_prov}» требует входа ({bad_msg}) — недоступные задачи помечаются ошибкой и пропускаются, остальные площадки и локальные .torrent продолжают работу."
                        )
                        await self._emit(
                            {
                                "type": "queue_alert",
                                "provider": bad_prov,
                                "reason": self._last_queue_alert,
                            }
                        )
                except InterruptedError:
                    self.db.update_task(task.id, stage="queued", message="Приостановлено пользователем")
                    break
                finally:
                    self._current_task_id = None
                    await self._emit({"type": "queue_state", "state": self.state_dict()})
        finally:
            self._running = False
            self._current_task_id = None
            await self._emit({"type": "queue_state", "state": self.state_dict()})

    def _safe_delete_source(self, task: TaskRecord, source_path: Path) -> bool:
        try:
            if source_path.is_file():
                source_path.unlink(missing_ok=True)
                self.db.add_log(task.id, f"Исходник на Диске 1 удалён: {source_path.name}")
                return True
        except OSError as exc:
            self.db.add_log(task.id, f"Не удалось удалить исходник {source_path.name}: {exc}", level="WARN")
        return False

    async def process_single_task(
        self,
        task_id: int,
        settings: Optional[AppSettings] = None,
        resolver_override: Optional[BinaryResolver] = None,
    ) -> TaskRecord:
        """Process one task through Dedup -> Disk 1 -> Disk 2 -> Disk 3 -> Cleanup."""
        cfg = settings or self.db.get_settings()
        resolver = resolver_override or BinaryResolver(cfg)
        task = self.db.get_task(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        disk1 = Path(normalize_runtime_path(cfg.disk1_path))
        disk2 = Path(normalize_runtime_path(cfg.disk2_path))
        disk3 = Path(normalize_runtime_path(cfg.disk3_path))
        for d in (disk1, disk2, disk3):
            d.mkdir(parents=True, exist_ok=True)

        dest_d2 = disk2 / f"{task.item_id}.mp4"
        dest_d3 = disk3 / task.item_id

        # 0. Deduplication check
        if not cfg.overwrite_existing:
            d2_done = is_disk2_ready(dest_d2)
            d3_done = is_disk3_ready(dest_d3)
            if d2_done and d3_done:
                existing_d1 = find_existing_disk1_source(str(disk1), task.item_id)
                deleted = False
                if existing_d1 and cfg.delete_source_after_processing:
                    deleted = self._safe_delete_source(task, existing_d1)
                updated = self.db.update_task(
                    task.id,
                    stage="skipped",
                    download_progress=100.0,
                    transcode_progress=100.0,
                    stills_progress=100.0,
                    disk2_path=str(dest_d2),
                    disk3_dir=str(dest_d3),
                    source_deleted=deleted or not bool(existing_d1),
                    message="Пропущено (уже готово на Дисках 2 и 3)",
                    error="",
                )
                assert updated is not None
                self.db.add_log(task.id, "Дедуп: готовые файлы найдены на Дисках 2 и 3 — пропуск.")
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
                return updated

        # 1. Stage 1 — Disk 1 (Download Video + Audio, or pick existing file on Disk 1)
        source_path: Optional[Path] = find_existing_disk1_source(str(disk1), task.item_id)
        if cfg.overwrite_existing:
            source_path = None

        if source_path:
            self.db.add_log(task.id, f"Найден готовый исходник на Диске 1: {source_path.name}")
            task = self.db.update_task(
                task.id,
                download_progress=100.0,
                source_path=str(source_path),
                message=f"Исходник найден: {source_path.name}",
            ) or task
        else:
            if not task.source_url and not task.source_id and not task.episode_meta:
                return self._fail_task(task, "Нет ссылки/ID для скачивания и файл отсутствует на Диске 1")

            provider = self._make_provider(task.provider, cfg, resolver)
            resolved_items: list[ResolvedMediaItem] = []
            try:
                task = self.db.update_task(
                    task.id,
                    stage="downloading",
                    download_progress=1.0,
                    message="Получение потока (видео + звук)...",
                    error="",
                ) or task
                await self._emit({"type": "task_updated", "task": task.model_dump()})

                resolved_items = await provider.resolve(task)
            except ProviderNonVideoError as exc:
                updated = self.db.update_task(
                    task.id,
                    stage="skipped",
                    error=str(exc),
                    message=f"Пропущено (не видео): {exc}",
                )
                self.db.add_log(task.id, str(exc), level="WARN")
                assert updated is not None
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
                return updated
            except ProviderAuthError as exc:
                self._last_auth_error = (task.provider, str(exc))
                return self._fail_task(task, str(exc))
            except Exception as exc:
                return await self._handle_retry_or_fail(task, cfg, f"Ошибка получения источника: {exc}")

            # Handle series expansion into per-episode tasks so Disk 1 is freed after each episode
            if len(resolved_items) > 1 and task.episode is None:
                created_count = 0
                for idx, ep_item in enumerate(resolved_items, start=1):
                    snum = ep_item.season or 1
                    enum = ep_item.episode or idx
                    ep_meta = {
                        "torrent_topic_id": ep_item.meta.get("topic_id", ""),
                        "download_url": ep_item.download_url,
                        "is_hls": ep_item.is_hls,
                    }
                    ep_task = self.db.create_episode_task(
                        parent=task,
                        item_id=ep_item.item_id,
                        title=ep_item.title,
                        season=snum,
                        episode=enum,
                        episode_meta=ep_meta,
                    )
                    if ep_task:
                        created_count += 1
                updated = self.db.update_task(
                    task.id,
                    stage="completed",
                    download_progress=100.0,
                    transcode_progress=100.0,
                    stills_progress=100.0,
                    message=f"Сериал разбит на {created_count} серий (добавлены в очередь)",
                )
                self.db.add_log(task.id, f"Автоматически добавлено {created_count} серий в очередь.")
                assert updated is not None
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
                return updated

            chosen_item = resolved_items[0]

            def _dl_cb(pct: float, msg: str) -> None:
                t = self.db.update_task(task.id, download_progress=round(pct, 1), message=msg)
                if t:
                    self._emit_task_threadsafe(t, force=(pct >= 100.0))

            try:
                source_path = await asyncio.to_thread(
                    provider.download_item,
                    chosen_item,
                    disk1,
                    _dl_cb,
                    self._cancel_event,
                )
            except InterruptedError:
                raise
            except ProviderAuthError as exc:
                self._last_auth_error = (task.provider, str(exc))
                return self._fail_task(task, str(exc))
            except ProviderError as exc:
                if not exc.retryable:
                    return self._fail_task(task, str(exc))
                return await self._handle_retry_or_fail(task, cfg, str(exc))
            except Exception as exc:
                return await self._handle_retry_or_fail(task, cfg, f"Ошибка скачивания: {exc}")

            task = self.db.update_task(
                task.id,
                download_progress=100.0,
                source_path=str(source_path),
                message=f"Скачано на Диск 1: {source_path.name}",
            ) or task
            self.db.add_log(task.id, f"Скачано на Диск 1: {source_path.name}")
            await self._emit({"type": "task_updated", "task": task.model_dump()})

        assert source_path is not None

        # Probe source metadata (audio / HDR info)
        try:
            media_info = await asyncio.to_thread(probe_media, source_path, resolver, True)
            task = self.db.update_task(
                task.id,
                was_hdr=media_info.is_hdr,
                has_audio=media_info.best_audio_index is not None,
            ) or task
        except Exception as exc:
            return self._fail_task(task, f"Не удалось прочитать видеофайл {source_path.name}: {exc}")

        # 2. Stage 2 — Disk 2 (Transcode to 480p @ 8fps H.264 SDR + 48kHz Mono AAC)
        if cfg.overwrite_existing or not is_disk2_ready(dest_d2):
            task = self.db.update_task(
                task.id,
                stage="transcoding",
                transcode_progress=1.0,
                message="Перекодирование для Диска 2 (480p 8fps + звук)...",
            ) or task
            await self._emit({"type": "task_updated", "task": task.model_dump()})

            def _tr_cb(pct: float, msg: str) -> None:
                t = self.db.update_task(task.id, transcode_progress=round(pct, 1), message=msg)
                if t:
                    self._emit_task_threadsafe(t, force=(pct >= 100.0))

            try:
                await asyncio.to_thread(
                    transcode_to_disk2,
                    source_path,
                    dest_d2,
                    resolver,
                    cfg,
                    _tr_cb,
                    self._cancel_event,
                    media_info,
                )
            except InterruptedError:
                raise
            except Exception as exc:
                return self._fail_task(task, f"Ошибка перекодирования: {exc}")

            task = self.db.update_task(
                task.id,
                transcode_progress=100.0,
                disk2_path=str(dest_d2),
                message=f"Диск 2 готов: {dest_d2.name}",
            ) or task
            self.db.add_log(task.id, f"Перекодировано на Диск 2: {dest_d2.name}")
            await self._emit({"type": "task_updated", "task": task.model_dump()})
        else:
            task = self.db.update_task(task.id, transcode_progress=100.0, disk2_path=str(dest_d2)) or task
            self.db.add_log(task.id, "Дедуп: файл на Диске 2 уже готов — пропускаю этап перекодирования.")

        # 3. Stage 3 — Disk 3 (Extract flat lossless .webp stills from Disk 1 source)
        if cfg.overwrite_existing or not is_disk3_ready(dest_d3):
            if cfg.overwrite_existing and dest_d3.exists():
                shutil.rmtree(dest_d3, ignore_errors=True)
            task = self.db.update_task(
                task.id,
                stage="extracting",
                stills_progress=1.0,
                message="Нарезка стиллов (Диск 3)...",
            ) or task
            await self._emit({"type": "task_updated", "task": task.model_dump()})

            def _st_cb(pct: float, msg: str) -> None:
                t = self.db.update_task(task.id, stills_progress=round(pct, 1), message=msg)
                if t:
                    self._emit_task_threadsafe(t, force=(pct >= 100.0))

            try:
                job_res = await asyncio.to_thread(
                    extract_stills_to_disk3,
                    source_path,
                    dest_d3,
                    resolver,
                    cfg.chunk_seconds,
                    cfg.assume_bt709_sdr,
                    cfg.tonemap_hdr_to_sdr,
                    cfg.stills_max_width,
                    cfg.scene_threshold,
                    0.0,
                    None,
                    _st_cb,
                    self._cancel_event,
                    cfg.stills_only_sharpest,
                    cfg.stills_contact_sheets,
                )
            except InterruptedError:
                raise
            except Exception as exc:
                return self._fail_task(task, f"Ошибка нарезки стиллов: {exc}")

            total_frames = int(job_res.get("frame_count") or len(job_res.get("frames") or []))
            task = self.db.update_task(
                task.id,
                stills_progress=100.0,
                disk3_dir=str(dest_d3),
                message=f"Диск 3 готов ({total_frames} стиллов)",
            ) or task
            self.db.add_log(task.id, f"Стиллы сохранены на Диск 3: {dest_d3} ({total_frames} кадров)")
            await self._emit({"type": "task_updated", "task": task.model_dump()})
        else:
            task = self.db.update_task(task.id, stills_progress=100.0, disk3_dir=str(dest_d3)) or task
            self.db.add_log(task.id, "Дедуп: стиллы на Диске 3 уже готовы — пропускаю нарезку.")

        # 4. Stage 4 — Immediate cleanup of heavy Disk 1 source after Disk 2 & Disk 3 succeed
        deleted = False
        if cfg.delete_source_after_processing and is_disk2_ready(dest_d2) and is_disk3_ready(dest_d3):
            self.db.update_task(task.id, stage="cleaning", message="Очистка исходника на Диске 1...")
            deleted = self._safe_delete_source(task, source_path)

        done_msg = "Готово (исходник удалён)" if deleted else "Готово"
        final = self.db.update_task(
            task.id,
            stage="completed",
            download_progress=100.0,
            transcode_progress=100.0,
            stills_progress=100.0,
            disk2_path=str(dest_d2),
            disk3_dir=str(dest_d3),
            source_deleted=deleted,
            error="",
            message=done_msg,
        )
        assert final is not None
        await self._emit({"type": "task_updated", "task": final.model_dump()})
        return final

    async def _handle_retry_or_fail(self, task: TaskRecord, cfg: AppSettings, error_msg: str) -> TaskRecord:
        if task.retries < cfg.max_retries:
            nxt = task.retries + 1
            self.db.add_log(task.id, f"Попытка {nxt}/{cfg.max_retries} после ошибки: {error_msg}", level="WARN")
            updated = self.db.update_task(
                task.id,
                stage="queued",
                retries=nxt,
                error=error_msg,
                message=f"Повтор {nxt}/{cfg.max_retries}...",
            )
            await asyncio.sleep(min(10.0, 2.0 * nxt))
            assert updated is not None
            await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return updated
        return self._fail_task(task, error_msg)

    def _fail_task(self, task: TaskRecord, error_msg: str) -> TaskRecord:
        self.db.add_log(task.id, error_msg, level="ERROR")
        updated = self.db.update_task(
            task.id,
            stage="failed",
            error=error_msg,
            message=f"Ошибка: {error_msg[:120]}",
        )
        assert updated is not None
        if self._loop and self._broadcast_cb:
            asyncio.run_coroutine_threadsafe(
                self._emit({"type": "task_updated", "task": updated.model_dump()}),
                self._loop,
            )
        return updated
