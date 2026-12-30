"""System status, installer, VPN guard, filesystem picker, and settings routes."""
from __future__ import annotations

import asyncio
import os
import signal
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.deps import get_browser_auth, get_db, get_installer, get_torrents_dir, get_vault, get_worker, get_ws_hub
from app.config import browse_directory, list_system_roots, normalize_runtime_path, sanitize_filename
from app.models import MkdirRequest, SettingsUpdate
from app.network import check_network_status, fetch_external_ip_info
from app.services.system_service import build_system_status

router = APIRouter()


@router.get("/api/system/status")
async def system_status(request: Request):
    return await build_system_status(
        db=get_db(request),
        vault=get_vault(request),
        worker=get_worker(request),
        installer=get_installer(request),
        torrents_dir=get_torrents_dir(request),
        ws_hub=get_ws_hub(request),
    )


@router.post("/api/system/shutdown")
async def api_system_shutdown(request: Request, dry_run: bool = Query(default=False)):
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Shutdown разрешён только локально")
    await get_browser_auth(request).shutdown()
    await get_worker(request).pause()
    if not dry_run:
        def _graceful_stop() -> None:
            try:
                sig = signal.SIGTERM if os.name != "nt" else signal.SIGINT
                os.kill(os.getpid(), sig)
            except Exception:
                os._exit(0)

        threading.Timer(0.2, _graceful_stop).start()
        fallback = threading.Timer(3.0, lambda: os._exit(0))
        fallback.daemon = True
        fallback.start()
    return {"ok": True, "shutting_down": True}


@router.post("/api/system/install-all")
async def api_install_all(request: Request):
    return await get_installer(request).trigger_install_all(get_ws_hub(request))


@router.post("/api/system/install-ffmpeg")
async def api_install_ffmpeg(request: Request):
    return await get_installer(request).trigger_install_all(get_ws_hub(request))


@router.get("/api/network/vpn")
async def api_vpn_status(request: Request):
    return (await check_network_status(get_db(request).get_settings())).model_dump()


@router.post("/api/network/remember-home-ip")
async def api_remember_home_ip(request: Request):
    db = get_db(request)
    info = await fetch_external_ip_info()
    ip = info.get("ip") or ""
    if not ip:
        raise HTTPException(status_code=503, detail="Не удалось определить текущий внешний IP")
    settings = db.get_settings()
    settings.vpn_home_ip = ip
    db.save_settings(settings)
    return {"home_ip": ip, "settings": settings.model_dump()}


@router.get("/api/fs/roots")
async def api_fs_roots():
    return {"roots": await asyncio.to_thread(list_system_roots)}


@router.get("/api/fs/browse")
async def api_fs_browse(path: str = Query(default="")):
    try:
        return await asyncio.to_thread(browse_directory, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/fs/mkdir")
async def api_fs_mkdir(req: MkdirRequest):
    base = Path(normalize_runtime_path(req.path)).expanduser().resolve()
    if not base.is_dir():
        raise HTTPException(status_code=400, detail="Родительская папка не найдена")
    folder_name = sanitize_filename(req.name)
    new_dir = base / folder_name
    try:
        new_dir.mkdir(parents=True, exist_ok=True)
        return {"path": str(new_dir), "name": new_dir.name}
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Не удалось создать папку: {exc}")


@router.get("/api/settings")
async def api_get_settings(request: Request):
    return get_db(request).get_settings().model_dump()


@router.put("/api/settings")
async def api_update_settings(request: Request, patch: SettingsUpdate):
    db = get_db(request)
    current = db.get_settings()
    updated_data = current.model_dump()
    for k, v in patch.model_dump(exclude_none=True).items():
        if k in ("disk1_path", "disk2_path", "disk3_path") and isinstance(v, str) and v.strip():
            v = normalize_runtime_path(v)
        updated_data[k] = v
    updated = current.__class__.model_validate(updated_data)
    db.save_settings(updated)
    return updated.model_dump()
