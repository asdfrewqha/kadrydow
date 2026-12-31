"""Multi-role async pipeline orchestrator with parallel downloads and strict stage timeouts.

Supported roles (`KADRO_ROLE` env var or `role` argument):
  - `"all"`        : native single-process mode (parallel downloaders + transcoder + stills)
  - `"downloader"` : `kadro-web` Docker container (parallel downloads -> stage `downloaded`)
  - `"transcoder"` : `kadro-transcoder` Docker container (`downloaded` -> FFmpeg -> `transcoded`)
  - `"stills"`     : `kadro-stills` Docker container (`transcoded` -> flat .webp -> cleanup -> `completed`)
"""
from __future__ import annotations

import asyncio
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Coroutine, Literal, Optional

from app.config import BinaryResolver, get_disk_usage, normalize_runtime_path
from app.db import PipelineDB
from app.media.disk_state import disk2_video_path, disk3_state, is_disk2_ready, is_disk3_ready
from app.media.probe import MediaInfo, probe_media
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

WorkerRole = Literal["all", "downloader", "transcoder", "stills"]
EventBroadcast = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]

_VALID_ROLES = {"all", "downloader", "transcoder", "stills"}
_MIN_FREE_GB_FOR_PARALLEL = 8.0
_MAX_DOWNLOAD_SLOTS = 8


class _TaskCancelToken:
    """Combines a global pause event with a per-task timeout timer so timeouts kill only one task."""

    def __init__(self, global_cancel: threading.Event, timeout_seconds: Optional[float] = None):
        self._global_cancel = global_cancel
        self._local_cancel = threading.Event()
        self.timed_out = False
        self.timeout_seconds = float(timeout_seconds) if timeout_seconds else 0.0
        self._timer: Optional[threading.Timer] = None
        if self.timeout_seconds > 0:
            self._timer = threading.Timer(self.timeout_seconds, self._on_timeout)
            self._timer.daemon = True
            self._timer.start()

    def _on_timeout(self) -> None:
        self.timed_out = True
        self._local_cancel.set()

    def is_set(self) -> bool:
        return self._global_cancel.is_set() or self._local_cancel.is_set()

    def set(self) -> None:
        self._local_cancel.set()

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


class PipelineWorker:
    def __init__(
        self,
        db: PipelineDB,
        vault: CredentialVault,
        broadcast_cb: Optional[EventBroadcast] = None,
        role: Optional[WorkerRole] = None,
    ):
        env_role = (os.environ.get("KADRO_ROLE") or "all").strip().lower()
        chosen = (role or env_role or "all").strip().lower()
        self.role: WorkerRole = chosen if chosen in _VALID_ROLES else "all"  # type: ignore[assignment]
        self.db = db
        self.vault = vault
        self._broadcast_cb = broadcast_cb
        self._running = False
        self._bg_sync_running = False
        self._persistent_bg_sync = False
        self._bg_sync_task: Optional[asyncio.Task] = None
        self._loop_task: Optional[asyncio.Task] = None
        self._loop_tasks: list[asyncio.Task] = []
        self._cancel_event = threading.Event()
        self._active_downloads: set[int] = set()
        self._active_transcode_id: Optional[int] = None
        self._active_stills_id: Optional[int] = None
        self._blocked_auth: dict[str, tuple[tuple[bool, bool, int], str]] = {}
        self._verified_providers: set[str] = set()
        self._provider_gates: dict[str, asyncio.Lock] = {}
        self._last_progress_emit: dict[int, float] = {}
        self._last_vpn_reason = ""
        self._last_queue_alert = ""
        self._last_auth_error: Optional[tuple[str, str]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._last_sync_ts = ""
        self._vpn_check_lock = asyncio.Lock()
        self._vpn_last_check = 0.0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def current_task_id(self) -> Optional[int]:
        if self._active_downloads:
            return next(iter(self._active_downloads))
        if self._active_transcode_id is not None:
            return self._active_transcode_id
        return self._active_stills_id

    def _active_task_ids(self) -> list[int]:
        ids = set(self._active_downloads)
        if self._active_transcode_id is not None:
            ids.add(self._active_transcode_id)
        if self._active_stills_id is not None:
            ids.add(self._active_stills_id)
        return sorted(ids)

    def state_dict(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "role": self.role,
            "current_task_id": self.current_task_id,
            "active_task_ids": self._active_task_ids(),
            "active_downloads": len(self._active_downloads),
            "active_transcode_id": self._active_transcode_id,
            "active_stills_id": self._active_stills_id,
            "counts": self.db.task_counts(),
            "vpn_alert": self._last_vpn_reason,
            "queue_alert": self._last_queue_alert,
        }

    def heartbeat_payload(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "active_downloads": len(self._active_downloads),
            "active_transcode_id": self._active_transcode_id,
            "active_stills_id": self._active_stills_id,
        }

    async def _emit(self, payload: dict[str, Any]) -> None:
        if self._broadcast_cb:
            try:
                await self._broadcast_cb(payload)
            except Exception:
                pass

    def _emit_task_threadsafe(self, task: TaskRecord, force: bool = False) -> None:
        now = time.monotonic()
        last = self._last_progress_emit.get(task.id, 0.0)
        if not force and (now - last) < 0.25:
            return
        self._last_progress_emit[task.id] = now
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

    def _provider_auth_sig(self, provider: str) -> tuple[bool, bool, int]:
        summary = self.vault.summary(provider)
        has_api = bool(summary.get("has_api_token") or summary.get("torznab_url"))
        return (has_api, bool(summary.get("has_cookies")), int(summary.get("cookie_count") or 0))

    def _get_provider_gate(self, provider: str) -> asyncio.Lock:
        lock = self._provider_gates.get(provider)
        if lock is None:
            lock = asyncio.Lock()
            self._provider_gates[provider] = lock
        return lock

    async def start_background_sync(self, persistent: bool = True) -> None:
        """Keep worker heartbeat alive and stream cross-container DB updates to WebSocket clients."""
        if persistent:
            self._persistent_bg_sync = True
        if self._bg_sync_running:
            return
        self._loop = asyncio.get_running_loop()
        self._bg_sync_running = True
        self._bg_sync_task = asyncio.create_task(self._heartbeat_and_sync_loop())

    async def stop_background_sync(self) -> None:
        self._bg_sync_running = False
        if self._bg_sync_task and not self._bg_sync_task.done():
            self._bg_sync_task.cancel()
            try:
                await self._bg_sync_task
            except (asyncio.CancelledError, Exception):
                pass
        self._bg_sync_task = None

    async def _heartbeat_and_sync_loop(self) -> None:
        while self._bg_sync_running:
            try:
                self.db.touch_heartbeat(self.role, self.heartbeat_payload())
                if self._broadcast_cb and self.role in ("downloader", "all"):
                    if not self._last_sync_ts:
                        self._last_sync_ts = self.db.latest_task_timestamp()
                    else:
                        updated = self.db.tasks_updated_since(self._last_sync_ts)
                        if updated:
                            self._last_sync_ts = max(t.updated_at for t in updated if t.updated_at)
                            for t in updated:
                                await self._emit({"type": "task_updated", "task": t.model_dump()})
                            await self._emit({"type": "queue_state", "state": self.state_dict()})
                if self._running and self.role in ("downloader", "all"):
                    has_active = bool(
                        self._active_downloads
                        or self._active_transcode_id is not None
                        or self._active_stills_id is not None
                    )
                    if not has_active and not self.db.has_active_or_pending_work():
                        self._running = False
                        self.db.set_queue_enabled(False)
                        await self._emit({"type": "queue_state", "state": self.state_dict()})
            except Exception:
                pass
            await asyncio.sleep(2.0)

    async def start(self) -> None:
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._cancel_event.clear()
        self._running = True
        self._last_vpn_reason = ""
        self._last_queue_alert = ""
        self._last_auth_error = None
        self._blocked_auth.clear()
        self._verified_providers.clear()
        self._provider_gates.clear()
        if self.role in ("all", "downloader"):
            self.db.set_queue_enabled(True)
        await self._emit({"type": "queue_state", "state": self.state_dict()})

        self._loop_tasks = []
        if self.role in ("all", "downloader"):
            for slot_idx in range(_MAX_DOWNLOAD_SLOTS):
                self._loop_tasks.append(asyncio.create_task(self._downloader_slot_loop(slot_idx)))
        if self.role in ("all", "transcoder"):
            self._loop_tasks.append(asyncio.create_task(self._transcoder_loop()))
        if self.role in ("all", "stills"):
            self._loop_tasks.append(asyncio.create_task(self._stills_loop()))
        if not self._bg_sync_running:
            await self.start_background_sync(persistent=False)
        self._loop_task = asyncio.create_task(self._supervise_loops())

    async def _supervise_loops(self) -> None:
        try:
            while self._running:
                if self.role in ("all", "downloader"):
                    has_active = bool(
                        self._active_downloads
                        or self._active_transcode_id is not None
                        or self._active_stills_id is not None
                    )
                    if not has_active and not self.db.has_active_or_pending_work():
                        self._running = False
                        self.db.set_queue_enabled(False)
                        break
                await asyncio.sleep(0.2)
        finally:
            if self._loop_tasks:
                await asyncio.gather(*self._loop_tasks, return_exceptions=True)
                self._loop_tasks = []
            if not self._persistent_bg_sync:
                await self.stop_background_sync()
            await self._emit({"type": "queue_state", "state": self.state_dict()})

    async def pause(self) -> None:
        self._running = False
        self._cancel_event.set()
        if self.role in ("all", "downloader"):
            self.db.set_queue_enabled(False)
        tasks = [t for t in self._loop_tasks if not t.done()]
        if self._loop_task and not self._loop_task.done():
            tasks.append(self._loop_task)
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                pass
        self._loop_tasks = []
        self._loop_task = None
        if not self._persistent_bg_sync:
            await self.stop_background_sync()
        await self._emit({"type": "queue_state", "state": self.state_dict()})

    def _can_run_without_auth(self, task: TaskRecord, settings: AppSettings, resolver: BinaryResolver) -> bool:
        disk1_str = normalize_runtime_path(settings.disk1_path)
        disk2_p = disk2_video_path(Path(normalize_runtime_path(settings.disk2_path)), task.item_id)
        disk3, _ = disk3_state(settings)
        return (
            (not settings.overwrite_existing and is_disk2_ready(disk2_p) and (disk3 is None or is_disk3_ready(disk3 / task.item_id)))
            or (find_existing_disk1_source(disk1_str, task.item_id) is not None)
            or (task.source_url or "").strip().lower().startswith("magnet:?")
            or (
                task.provider == "rutracker"
                and RuTrackerProvider(settings, self.vault, resolver).has_local_torrent(task)
            )
        )

    async def _check_vpn_guard(self, settings: AppSettings) -> bool:
        if not settings.vpn_require_active:
            return True
        async with self._vpn_check_lock:
            now = time.monotonic()
            if (now - self._vpn_last_check) < 10.0 and not self._last_vpn_reason:
                return True
            self._vpn_last_check = now
            net = await check_network_status(settings)
            if not net.vpn_ok:
                self._last_vpn_reason = net.reason or "VPN не активен — очередь поставлена на паузу"
                self._running = False
                self._cancel_event.set()
                self.db.set_queue_enabled(False)
                await self._emit({"type": "vpn_alert", "reason": self._last_vpn_reason, "network": net.model_dump()})
                return False
            self._last_vpn_reason = ""
            return True

    async def _downloader_slot_loop(self, slot_idx: int) -> None:
        while self._running:
            settings = self.db.get_settings()
            max_slots = max(1, min(_MAX_DOWNLOAD_SLOTS, int(settings.parallel_downloads or 2)))
            if slot_idx >= max_slots:
                await asyncio.sleep(0.5)
                continue

            # Disk 1 free-space backpressure when another download is already in flight
            if len(self._active_downloads) > 0:
                usage = get_disk_usage(settings.disk1_path)
                if usage.get("total_gb", 0.0) > 0 and usage.get("free_gb", 0.0) < _MIN_FREE_GB_FOR_PARALLEL:
                    await asyncio.sleep(2.0)
                    continue

            if not await self._check_vpn_guard(settings):
                break

            task = self.db.claim_next_task("queued", "downloading", "Подготовка к загрузке...")
            if not task:
                if (
                    slot_idx == 0
                    and not self._active_downloads
                    and not self._active_transcode_id
                    and not self._active_stills_id
                    and not self.db.has_active_or_pending_work()
                ):
                    self._running = False
                    self.db.set_queue_enabled(False)
                    await self._emit({"type": "queue_state", "state": self.state_dict()})
                    break
                await asyncio.sleep(0.6)
                continue

            resolver = BinaryResolver(settings)
            # Fast-fail auth-blocked providers so the queue never stalls
            if task.provider in self._blocked_auth:
                saved_sig, saved_reason = self._blocked_auth[task.provider]
                if self._provider_auth_sig(task.provider) != saved_sig:
                    del self._blocked_auth[task.provider]
                elif not self._can_run_without_auth(task, settings, resolver):
                    self._fail_task(task, f"Пропущено (нет доступа к «{task.provider}»): {saved_reason}")
                    await self._emit({"type": "queue_state", "state": self.state_dict()})
                    continue

            self._active_downloads.add(task.id)
            await self._emit({"type": "queue_state", "state": self.state_dict()})
            await self._emit({"type": "task_updated", "task": task.model_dump()})
            token = _TaskCancelToken(self._cancel_event, timeout_seconds=float(settings.download_timeout_seconds or 1800))
            try:
                src = await self._execute_download_stage(
                    task,
                    settings,
                    resolver,
                    token,
                    handover_to_downloaded=True,
                )
                if src is not None:
                    updated = self.db.get_task(task.id)
                    if updated:
                        await self._emit({"type": "task_updated", "task": updated.model_dump()})
            except InterruptedError:
                self.db.update_task(task.id, stage="queued", message="Приостановлено пользователем")
                break
            except Exception as exc:
                self._fail_task(task, f"Внутренняя ошибка загрузки: {exc}")
            finally:
                token.close()
                self._active_downloads.discard(task.id)
                self._last_progress_emit.pop(task.id, None)
                await self._emit({"type": "queue_state", "state": self.state_dict()})

    async def _transcoder_loop(self) -> None:
        while self._running:
            if self.role == "transcoder" and not self.db.is_queue_enabled():
                await asyncio.sleep(1.0)
                continue

            task = self.db.claim_next_task(
                "downloaded",
                "transcoding",
                "Сжатие для Диска 2 (MKV, все дорожки + кадры титров)...",
            )
            if not task:
                await asyncio.sleep(0.8)
                continue

            settings = self.db.get_settings()
            resolver = BinaryResolver(settings)
            self._active_transcode_id = task.id
            await self._emit({"type": "queue_state", "state": self.state_dict()})
            await self._emit({"type": "task_updated", "task": task.model_dump()})
            token = _TaskCancelToken(self._cancel_event, timeout_seconds=float(settings.processing_timeout_seconds or 2700))
            try:
                await self._execute_transcode_stage(
                    task,
                    settings,
                    resolver,
                    token,
                    handover_to_transcoded=True,
                )
            except InterruptedError:
                self.db.update_task(task.id, stage="downloaded", message="Пауза (готово к перекодированию)")
                break
            except Exception as exc:
                self._fail_task(task, f"Ошибка перекодирования: {exc}")
            finally:
                token.close()
                self._active_transcode_id = None
                self._last_progress_emit.pop(task.id, None)
                await self._emit({"type": "queue_state", "state": self.state_dict()})

    async def _stills_loop(self) -> None:
        while self._running:
            if self.role == "stills" and not self.db.is_queue_enabled():
                await asyncio.sleep(1.0)
                continue

            task = self.db.claim_next_task("transcoded", "extracting", "Нарезка стиллов (Диск 3)...")
            if not task:
                await asyncio.sleep(0.8)
                continue

            settings = self.db.get_settings()
            resolver = BinaryResolver(settings)
            self._active_stills_id = task.id
            await self._emit({"type": "queue_state", "state": self.state_dict()})
            await self._emit({"type": "task_updated", "task": task.model_dump()})
            token = _TaskCancelToken(self._cancel_event, timeout_seconds=float(settings.processing_timeout_seconds or 2700))
            try:
                await self._execute_stills_stage(task, settings, resolver, token)
            except InterruptedError:
                self.db.update_task(task.id, stage="transcoded", message="Пауза (готово к нарезке стиллов)")
                break
            except Exception as exc:
                self._fail_task(task, f"Ошибка нарезки стиллов: {exc}")
            finally:
                token.close()
                self._active_stills_id = None
                self._last_progress_emit.pop(task.id, None)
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

    def _resolve_task_source_path(self, task: TaskRecord, cfg: AppSettings) -> Optional[Path]:
        if task.source_path:
            sp = Path(normalize_runtime_path(task.source_path))
            if sp.is_file():
                return sp
        return find_existing_disk1_source(normalize_runtime_path(cfg.disk1_path), task.item_id)

    async def _record_auth_failure(self, provider: str, err_msg: str) -> None:
        self._last_auth_error = (provider, err_msg)
        self._blocked_auth[provider] = (self._provider_auth_sig(provider), err_msg)
        self._last_queue_alert = (
            f"Площадка «{provider}» требует входа ({err_msg}) — недоступные задачи помечаются ошибкой и пропускаются, "
            "остальные площадки и локальные .torrent продолжают работу."
        )
        await self._emit({"type": "queue_alert", "provider": provider, "reason": self._last_queue_alert})

    async def _execute_download_stage(
        self,
        task: TaskRecord,
        cfg: AppSettings,
        resolver: BinaryResolver,
        cancel_token: _TaskCancelToken,
        handover_to_downloaded: bool = True,
    ) -> Optional[Path]:
        disk1 = Path(normalize_runtime_path(cfg.disk1_path))
        disk2 = Path(normalize_runtime_path(cfg.disk2_path))
        disk3, d3_status = disk3_state(cfg)
        for d in filter(None, (disk1, disk2, disk3)):
            d.mkdir(parents=True, exist_ok=True)

        dest_d2 = disk2_video_path(disk2, task.item_id)
        dest_d3 = disk3 / task.item_id if disk3 else None

        # 0. Deduplication check
        if not cfg.overwrite_existing and is_disk2_ready(dest_d2) and (dest_d3 is None or is_disk3_ready(dest_d3)):
            existing_d1 = find_existing_disk1_source(str(disk1), task.item_id)
            deleted = False
            if existing_d1 and cfg.delete_source_after_processing and d3_status != "missing":
                deleted = self._safe_delete_source(task, existing_d1)
            updated = self.db.update_task(
                task.id,
                stage="skipped",
                download_progress=100.0,
                transcode_progress=100.0,
                stills_progress=100.0,
                disk2_path=str(dest_d2),
                disk3_dir=str(dest_d3 or ""),
                source_deleted=deleted or not bool(existing_d1),
                message="Пропущено (уже готово)",
                error="",
            )
            self.db.add_log(task.id, "Дедуп: готовые файлы найдены — пропуск.")
            if updated:
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return None

        # 1. Pick existing Disk 1 source or download
        source_path: Optional[Path] = None if cfg.overwrite_existing else find_existing_disk1_source(str(disk1), task.item_id)
        if source_path:
            self.db.add_log(task.id, f"Найден готовый исходник на Диске 1: {source_path.name}")
            update_fields: dict[str, Any] = {
                "download_progress": 100.0,
                "source_path": str(source_path),
                "message": f"Исходник найден: {source_path.name}",
            }
            if handover_to_downloaded:
                update_fields["stage"] = "downloaded"
                update_fields["message"] = f"Исходник найден — ожидает сжатия: {source_path.name}"
            updated = self.db.update_task(task.id, **update_fields)
            if updated:
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return source_path

        if not task.source_url and not task.source_id and not task.episode_meta:
            self._fail_task(task, "Нет ссылки/ID для скачивания и файл отсутствует на Диске 1")
            return None

        provider = self._make_provider(task.provider, cfg, resolver)
        resolved_items: list[ResolvedMediaItem] = []

        async def _resolve_once() -> list[ResolvedMediaItem]:
            updated_t = self.db.update_task(
                task.id,
                stage="downloading",
                download_progress=1.0,
                message="Получение потока (видео + звук)...",
                error="",
            )
            if updated_t:
                await self._emit({"type": "task_updated", "task": updated_t.model_dump()})
            return await provider.resolve(updated_t or task)

        needs_auth_gate = (
            task.provider not in self._verified_providers
            and not self._can_run_without_auth(task, cfg, resolver)
        )
        try:
            if needs_auth_gate:
                async with self._get_provider_gate(task.provider):
                    if task.provider in self._blocked_auth:
                        saved_sig, saved_reason = self._blocked_auth[task.provider]
                        if self._provider_auth_sig(task.provider) != saved_sig:
                            del self._blocked_auth[task.provider]
                        else:
                            self._fail_task(
                                task,
                                f"Пропущено (нет доступа к «{task.provider}»): {saved_reason}",
                            )
                            return None
                    resolved_items = await _resolve_once()
                    self._verified_providers.add(task.provider)
            else:
                resolved_items = await _resolve_once()
        except ProviderNonVideoError as exc:
            updated = self.db.update_task(
                task.id,
                stage="skipped",
                error=str(exc),
                message=f"Пропущено (не видео): {exc}",
            )
            self.db.add_log(task.id, str(exc), level="WARN")
            if updated:
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return None
        except ProviderAuthError as exc:
            await self._record_auth_failure(task.provider, str(exc))
            self._fail_task(task, str(exc))
            return None
        except Exception as exc:
            await self._handle_retry_or_fail(task, cfg, f"Ошибка получения источника: {exc}")
            return None

        # Expand series into individual episode tasks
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
            if updated:
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return None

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
                cancel_token,  # type: ignore[arg-type]
            )
        except InterruptedError:
            if cancel_token.timed_out:
                self._fail_task(task, f"Превышен таймаут скачивания ({int(cancel_token.timeout_seconds)} с)")
                return None
            raise
        except ProviderAuthError as exc:
            await self._record_auth_failure(task.provider, str(exc))
            self._fail_task(task, str(exc))
            return None
        except ProviderError as exc:
            if not exc.retryable:
                self._fail_task(task, str(exc))
            else:
                await self._handle_retry_or_fail(task, cfg, str(exc))
            return None
        except Exception as exc:
            if cancel_token.timed_out:
                self._fail_task(task, f"Превышен таймаут скачивания ({int(cancel_token.timeout_seconds)} с)")
            else:
                await self._handle_retry_or_fail(task, cfg, f"Ошибка скачивания: {exc}")
            return None

        update_fields = {
            "download_progress": 100.0,
            "source_path": str(source_path),
            "message": f"Скачано на Диск 1: {source_path.name}",
        }
        if handover_to_downloaded:
            update_fields["stage"] = "downloaded"
            update_fields["message"] = f"Скачано на Диск 1 — ожидает сжатия: {source_path.name}"
        task = self.db.update_task(task.id, **update_fields) or task
        self.db.add_log(task.id, f"Скачано на Диск 1: {source_path.name}")
        await self._emit({"type": "task_updated", "task": task.model_dump()})
        return source_path

    async def _execute_transcode_stage(
        self,
        task: TaskRecord,
        cfg: AppSettings,
        resolver: BinaryResolver,
        cancel_token: _TaskCancelToken,
        handover_to_transcoded: bool = True,
        media_info_override: Optional[MediaInfo] = None,
    ) -> bool:
        disk2 = Path(normalize_runtime_path(cfg.disk2_path))
        disk2.mkdir(parents=True, exist_ok=True)
        dest_d2 = disk2_video_path(disk2, task.item_id)

        if not cfg.overwrite_existing and is_disk2_ready(dest_d2):
            upd: dict[str, Any] = {"transcode_progress": 100.0, "disk2_path": str(dest_d2)}
            if handover_to_transcoded:
                upd["stage"] = "transcoded"
                upd["message"] = "Диск 2 готов (дедуп) — ожидает стиллов"
            updated = self.db.update_task(task.id, **upd)
            self.db.add_log(task.id, "Дедуп: файл на Диске 2 уже готов — пропускаю этап перекодирования.")
            if updated:
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return True

        source_path = self._resolve_task_source_path(task, cfg)
        if source_path is None:
            self.db.add_log(task.id, "Исходник на Диске 1 отсутствует — возврат задачи в очередь", level="WARN")
            updated = self.db.update_task(task.id, stage="queued", message="Исходник не найден — возврат в очередь")
            if updated:
                await self._emit({"type": "task_updated", "task": updated.model_dump()})
            return False

        media_info = media_info_override
        if media_info is None:
            try:
                media_info = await asyncio.to_thread(probe_media, source_path, resolver, True)
                task = self.db.update_task(
                    task.id,
                    source_path=str(source_path),
                    was_hdr=media_info.is_hdr,
                    has_audio=media_info.best_audio_index is not None,
                ) or task
            except Exception as exc:
                self._fail_task(task, f"Не удалось прочитать видеофайл {source_path.name}: {exc}")
                return False

        task = self.db.update_task(
            task.id,
            stage="transcoding",
            transcode_progress=1.0,
            message="Сжатие для Диска 2 (MKV, все дорожки + кадры титров)...",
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
                cancel_token,  # type: ignore[arg-type]
                media_info,
            )
        except InterruptedError:
            if cancel_token.timed_out:
                self._fail_task(task, f"Превышен таймаут перекодирования ({int(cancel_token.timeout_seconds)} с)")
                return False
            raise
        except TimeoutError as exc:
            self._fail_task(task, str(exc))
            return False
        except Exception as exc:
            self._fail_task(task, f"Ошибка перекодирования: {exc}")
            return False

        upd = {
            "transcode_progress": 100.0,
            "disk2_path": str(dest_d2),
            "message": f"Диск 2 готов: {dest_d2.name}",
        }
        if handover_to_transcoded:
            upd["stage"] = "transcoded"
            upd["message"] = f"Диск 2 готов — ожидает нарезки стиллов"
        task = self.db.update_task(task.id, **upd) or task
        self.db.add_log(task.id, f"Перекодировано на Диск 2: {dest_d2.name}")
        await self._emit({"type": "task_updated", "task": task.model_dump()})
        return True

    async def _execute_stills_stage(
        self,
        task: TaskRecord,
        cfg: AppSettings,
        resolver: BinaryResolver,
        cancel_token: _TaskCancelToken,
    ) -> bool:
        disk2 = Path(normalize_runtime_path(cfg.disk2_path))
        disk3, d3_status = disk3_state(cfg)
        dest_d2 = disk2_video_path(disk2, task.item_id)
        if disk3 is None:
            return await self._finish_without_stills(task, cfg, dest_d2, d3_status)
        disk3.mkdir(parents=True, exist_ok=True)
        dest_d3 = disk3 / task.item_id
        source_path = self._resolve_task_source_path(task, cfg)

        if cfg.overwrite_existing or not is_disk3_ready(dest_d3):
            if source_path is None:
                self.db.add_log(task.id, "Исходник на Диске 1 отсутствует — возврат задачи в очередь", level="WARN")
                updated = self.db.update_task(task.id, stage="queued", message="Исходник не найден — возврат в очередь")
                if updated:
                    await self._emit({"type": "task_updated", "task": updated.model_dump()})
                return False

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
                    cancel_token,  # type: ignore[arg-type]
                    cfg.stills_only_sharpest,
                    cfg.stills_contact_sheets,
                    int(cfg.processing_timeout_seconds or 2700),
                )
            except InterruptedError:
                if cancel_token.timed_out:
                    self._fail_task(task, f"Превышен таймаут нарезки стиллов ({int(cancel_token.timeout_seconds)} с)")
                    return False
                raise
            except TimeoutError as exc:
                self._fail_task(task, str(exc))
                return False
            except Exception as exc:
                self._fail_task(task, f"Ошибка нарезки стиллов: {exc}")
                return False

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

        deleted = False
        if (
            cfg.delete_source_after_processing
            and source_path is not None
            and is_disk2_ready(dest_d2)
            and is_disk3_ready(dest_d3)
        ):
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
        if final:
            await self._emit({"type": "task_updated", "task": final.model_dump()})
        return True

    async def _finish_without_stills(self, task: TaskRecord, cfg: AppSettings, dest_d2: Path, d3_status: str) -> bool:
        """Диск 3 не выбран или не подключён: завершить задачу без стиллов."""
        if not is_disk2_ready(dest_d2):
            self._fail_task(task, "Сжатая копия на Диске 2 не найдена")
            return False
        deleted = False
        if d3_status == "missing":
            # Диск могли отключить случайно: исходник сохраняем, чтобы стиллы можно было сделать позже
            msg = "Готово без стиллов: Диск 3 не подключён, исходник сохранён"
        else:
            source_path = self._resolve_task_source_path(task, cfg)
            if cfg.delete_source_after_processing and source_path is not None:
                deleted = self._safe_delete_source(task, source_path)
            msg = "Готово без стиллов: Диск 3 не выбран" + (" (исходник удалён)" if deleted else "")
        self.db.add_log(task.id, msg)
        final = self.db.update_task(
            task.id,
            stage="completed",
            download_progress=100.0,
            transcode_progress=100.0,
            stills_progress=100.0,
            disk2_path=str(dest_d2),
            disk3_dir="",
            source_deleted=deleted,
            error="",
            message=msg,
        )
        if final:
            await self._emit({"type": "task_updated", "task": final.model_dump()})
        return True

    async def process_single_task(
        self,
        task_id: int,
        settings: Optional[AppSettings] = None,
        resolver_override: Optional[BinaryResolver] = None,
    ) -> TaskRecord:
        """Process one task end-to-end sequentially (Dedup -> Disk 1 -> Disk 2 -> Disk 3 -> Cleanup)."""
        cfg = settings or self.db.get_settings()
        resolver = resolver_override or BinaryResolver(cfg)
        task = self.db.get_task(task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        dl_token = _TaskCancelToken(self._cancel_event, timeout_seconds=float(cfg.download_timeout_seconds or 1800))
        try:
            source_path = await self._execute_download_stage(
                task, cfg, resolver, dl_token, handover_to_downloaded=False
            )
        finally:
            dl_token.close()

        refreshed = self.db.get_task(task_id)
        assert refreshed is not None
        if source_path is None:
            return refreshed

        proc_token = _TaskCancelToken(self._cancel_event, timeout_seconds=float(cfg.processing_timeout_seconds or 2700))
        try:
            ok_d2 = await self._execute_transcode_stage(
                refreshed, cfg, resolver, proc_token, handover_to_transcoded=False
            )
            if not ok_d2:
                out = self.db.get_task(task_id)
                assert out is not None
                return out
            refreshed = self.db.get_task(task_id) or refreshed
            await self._execute_stills_stage(refreshed, cfg, resolver, proc_token)
        finally:
            proc_token.close()

        final = self.db.get_task(task_id)
        assert final is not None
        return final

    async def _handle_retry_or_fail(self, task: TaskRecord, cfg: AppSettings, error_msg: str) -> TaskRecord:
        if task.retries < cfg.max_retries:
            nxt = task.retries + 1
            self.db.add_log(task.id, f"Попытка {nxt}/{cfg.max_retries} после ошибки: {error_msg}", level="WARN")
            delay = min(10.0, 2.0 * nxt)
            self.db.update_task(
                task.id,
                retries=nxt,
                error=error_msg,
                message=f"Повтор {nxt}/{cfg.max_retries} через {int(delay)} с...",
            )
            elapsed = 0.0
            while elapsed < delay:
                if self._cancel_event.is_set() or not self._running:
                    raise InterruptedError("Пауза во время ожидания повтора")
                step = min(0.2, delay - elapsed)
                await asyncio.sleep(step)
                elapsed += step
            updated = self.db.update_task(
                task.id,
                stage="queued",
                retries=nxt,
                error=error_msg,
                message=f"Повтор {nxt}/{cfg.max_retries}...",
            )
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
