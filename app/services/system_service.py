"""System status aggregation, cached git metadata, and component installation orchestration."""
from __future__ import annotations

import asyncio
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from app.config import APP_ROOT, BinaryResolver, get_disk_usage
from app.db import PipelineDB
from app.media.installer import install_all_components
from app.providers.aria2_rpc import Aria2RpcClient
from app.security import CredentialVault
from app.services.ws_hub import WebSocketHub
from app.worker import PipelineWorker

_GIT_LOCK = threading.Lock()
_GIT_CACHE_AT = 0.0
_GIT_CACHE_VAL: dict[str, str] | None = None


def _run_git(*args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(APP_ROOT),
            capture_output=True,
            text=True,
            timeout=3,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def get_git_version_info(force: bool = False, ttl_sec: float = 15.0) -> dict[str, str]:
    """Return cached git branch, commit, and latest tag without spawning subprocesses per request."""
    global _GIT_CACHE_AT, _GIT_CACHE_VAL
    now = time.monotonic()
    with _GIT_LOCK:
        if not force and _GIT_CACHE_VAL is not None and (now - _GIT_CACHE_AT) < ttl_sec:
            return dict(_GIT_CACHE_VAL)
    info = {
        "branch": _run_git("rev-parse", "--abbrev-ref", "HEAD") or os.environ.get("KADRO_GIT_BRANCH") or "unknown",
        "commit": _run_git("rev-parse", "--short", "HEAD") or os.environ.get("KADRO_GIT_COMMIT") or "unknown",
        "tag": _run_git("describe", "--tags", "--abbrev=0") or os.environ.get("KADRO_GIT_TAG") or "dev",
    }
    with _GIT_LOCK:
        _GIT_CACHE_VAL = dict(info)
        _GIT_CACHE_AT = time.monotonic()
    return info


STARTUP_GIT_INFO = get_git_version_info(force=True)


class ComponentInstallManager:
    """Tracks background FFmpeg/aria2c installation state and broadcasts updates over WebSocket."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {"busy": False, "percent": 0.0, "message": "", "error": ""}

    async def trigger_install_all(self, ws_hub: WebSocketHub) -> dict[str, Any]:
        if self.state["busy"]:
            return {"ok": True, "already_running": True}
        self.state.update(busy=True, percent=1.0, message="Подготовка к установке...", error="")
        loop = asyncio.get_running_loop()

        def _cb(msg: str, pct: float) -> None:
            self.state.update(message=msg, percent=round(pct, 1))
            asyncio.run_coroutine_threadsafe(
                ws_hub.broadcast({"type": "components_install", "state": dict(self.state)}),
                loop,
            )

        async def _runner() -> None:
            try:
                await asyncio.to_thread(install_all_components, _cb)
                self.state.update(busy=False, percent=100.0, message="Все компоненты установлены!", error="")
            except Exception as exc:
                self.state.update(busy=False, error=str(exc), message=f"Ошибка: {exc}")
            await ws_hub.broadcast({"type": "components_install", "state": dict(self.state)})

        asyncio.create_task(_runner())
        return {"ok": True}


def _count_saved_torrents(torrents_dir: Path) -> int:
    if not torrents_dir.is_dir():
        return 0
    return sum(1 for _ in torrents_dir.glob("*.torrent"))


async def build_system_status(
    db: PipelineDB,
    vault: CredentialVault,
    worker: PipelineWorker,
    installer: ComponentInstallManager,
    torrents_dir: Path,
    ws_hub: WebSocketHub,
) -> dict[str, Any]:
    """Assemble /api/system/status payload without blocking the asyncio event loop."""
    settings = db.get_settings()
    resolver = BinaryResolver(settings)
    rpc = Aria2RpcClient.from_env()

    disk_git, binaries, saved_torrents_count, d1, d2, d3, rpc_ok = await asyncio.gather(
        asyncio.to_thread(get_git_version_info),
        asyncio.to_thread(resolver.status_dict),
        asyncio.to_thread(_count_saved_torrents, torrents_dir),
        asyncio.to_thread(get_disk_usage, settings.disk1_path),
        asyncio.to_thread(get_disk_usage, settings.disk2_path),
        asyncio.to_thread(get_disk_usage, settings.disk3_path),
        asyncio.to_thread(rpc.ping, 1.5) if rpc is not None else asyncio.sleep(0, result=False),
    )

    if rpc_ok:
        binaries["aria2c_rpc_ok"] = True
        binaries["torrent_ready"] = True
        binaries["all_ready"] = bool(binaries["ffmpeg_ok"])
    else:
        binaries["aria2c_rpc_ok"] = False

    hbs = db.get_heartbeats(max_age_sec=15.0)
    is_multi = worker.role == "downloader" or rpc is not None
    services = {
        "mode": "multi" if is_multi else "single",
        "role": worker.role,
        "bittorrent_rpc": bool(rpc_ok),
        "transcoder_online": bool(hbs.get("transcoder", {}).get("online")) if is_multi else True,
        "stills_online": bool(hbs.get("stills", {}).get("online")) if is_multi else True,
        "parallel_downloads": int(settings.parallel_downloads or 2),
        "heartbeats": hbs,
    }
    return {
        "binaries": binaries,
        "services": services,
        "disks": {"disk1": d1, "disk2": d2, "disk3": d3},
        "queue": worker.state_dict(),
        "vault_backend": vault.backend_name,
        "git_version": STARTUP_GIT_INFO,
        "disk_git_version": disk_git,
        "restart_needed": bool(disk_git.get("commit") != STARTUP_GIT_INFO.get("commit")),
        "is_docker": os.environ.get("KADRO_DOCKER") == "1",
        "saved_torrents_count": saved_torrents_count,
        "ws_clients": ws_hub.client_count,
        "components_install": installer.state,
        "ffmpeg_install": installer.state,
    }
