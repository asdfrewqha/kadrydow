"""FastAPI server, REST API, WebSocket live progress hub, built-in + user CSV catalog, and static SPA."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.browser_auth import BrowserLoginManager
from app.config import (
    APP_ROOT,
    PRESETS_CSV_DIR,
    STATIC_DIR,
    TORRENTS_DIR,
    USER_CSV_DIR,
    BinaryResolver,
    browse_directory,
    get_disk_usage,
    list_system_roots,
    normalize_runtime_path,
    sanitize_filename,
)
from app.csv_parser import parse_csv_bytes, parse_csv_file
from app.db import PipelineDB
from app.media.installer import install_all_components
from app.media.stills_extractor import flatten_all_disk3_dirs
from app.media.test_dataset import generate_local_test_dataset
from app.models import (
    BrowserCookieImportRequest,
    CredentialSaveRequest,
    MkdirRequest,
    ParsedCsvRow,
    SettingsUpdate,
)
from app.network import check_network_status, fetch_external_ip_info
from app.providers.aria2_rpc import Aria2RpcClient
from app.providers.base import ProviderAuthError
from app.providers.bencode import extract_torrent_metadata, is_torrent_bytes
from app.providers.kinopub import KinopubProvider
from app.providers.torrent_rt import RuTrackerProvider
from app.providers.web_hls import WebHlsProvider
from app.security import CredentialVault, PROVIDER_LOGIN_URLS, import_cookies_from_browser, normalize_cookie_input
from app.worker import PipelineWorker


class DirectLoginBody(BaseModel):
    username: str = ""
    password: str = ""
    login_url: str = ""


class BrowserLoginBody(BaseModel):
    login_url: str = ""
    custom_domain: str = ""


class WebSocketHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self._clients:
            return
        dead: list[WebSocket] = []
        raw = json.dumps(payload, ensure_ascii=False)
        for ws in list(self._clients):
            try:
                await ws.send_text(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)


def _git_version_info() -> dict[str, str]:
    def _git(*args: str) -> str:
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

    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    sha = _git("rev-parse", "--short", "HEAD")
    tag = _git("describe", "--tags", "--abbrev=0")
    return {"branch": branch or "unknown", "commit": sha or "unknown", "tag": tag or "dev"}


def _safe_csv_path(filename: str, source: str = "") -> tuple[Path, str]:
    """Resolve a CSV path safely inside PRESETS_CSV_DIR or USER_CSV_DIR."""
    clean_name = Path(filename).name
    if source == "builtin":
        target = (PRESETS_CSV_DIR / clean_name).resolve()
        if target.parent == PRESETS_CSV_DIR.resolve() and target.is_file():
            return target, "builtin"
    elif source == "user":
        target = (USER_CSV_DIR / clean_name).resolve()
        if target.parent == USER_CSV_DIR.resolve() and target.is_file():
            return target, "user"
    else:
        for base, kind in ((USER_CSV_DIR, "user"), (PRESETS_CSV_DIR, "builtin")):
            target = (base / clean_name).resolve()
            if target.parent == base.resolve() and target.is_file():
                return target, kind
    raise HTTPException(status_code=404, detail=f"CSV файл не найден: {clean_name}")


def _save_uploaded_csv(filename: str, raw: bytes) -> str:
    USER_CSV_DIR.mkdir(parents=True, exist_ok=True)
    stem = sanitize_filename(Path(filename).stem, max_len=100)
    safe_name = f"{stem}.csv"
    target = (USER_CSV_DIR / safe_name).resolve()
    if target.parent != USER_CSV_DIR.resolve():
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    target.write_bytes(raw)
    return safe_name


def _list_catalog() -> dict[str, list[dict[str, Any]]]:
    builtin = []
    if PRESETS_CSV_DIR.is_dir():
        for p in sorted(PRESETS_CSV_DIR.glob("*.csv")):
            try:
                builtin.append(
                    {"name": p.name, "size_kb": round(p.stat().st_size / 1024, 1), "source": "builtin", "deletable": False}
                )
            except OSError:
                continue
    user = []
    if USER_CSV_DIR.is_dir():
        for p in sorted(USER_CSV_DIR.glob("*.csv")):
            try:
                user.append(
                    {"name": p.name, "size_kb": round(p.stat().st_size / 1024, 1), "source": "user", "deletable": True}
                )
            except OSError:
                continue
    return {"builtin": builtin, "user": user}


STARTUP_GIT_INFO = _git_version_info()


def _migrate_misplaced_torrents(torrents_dir: Path = TORRENTS_DIR) -> int:
    """Move any .torrent files mistakenly saved as .csv into torrents_dir and remove the bogus .csv."""
    moved = 0
    if not USER_CSV_DIR.is_dir():
        return 0
    torrents_dir.mkdir(parents=True, exist_ok=True)
    for p in list(USER_CSV_DIR.glob("*.csv")):
        try:
            raw = p.read_bytes()
            if not is_torrent_bytes(raw):
                continue
            meta = extract_torrent_metadata(raw, p.name)
            tid = meta.get("topic_id") or ""
            dest_name = f"t{tid}.torrent" if tid else f"{sanitize_filename(p.stem, max_len=100)}.torrent"
            dest = torrents_dir / dest_name
            if not dest.exists():
                dest.write_bytes(raw)
            p.unlink(missing_ok=True)
            moved += 1
        except OSError:
            continue
    return moved


def _ingest_single_torrent(
    raw_name: str,
    data: bytes,
    db: PipelineDB,
    cfg: Any,
    torrents_dir: Path,
    save_file: bool = True,
) -> dict[str, Any]:
    """Validate, optionally save, and enqueue/requeue a single .torrent file."""
    if not is_torrent_bytes(data):
        return {"valid": False}

    meta = extract_torrent_metadata(data, raw_name)
    topic_id = meta.get("topic_id") or ""
    stem_safe = sanitize_filename(Path(raw_name).stem, max_len=100)
    dest_name = f"t{topic_id}.torrent" if topic_id else f"{stem_safe}.torrent"

    if save_file:
        torrents_dir.mkdir(parents=True, exist_ok=True)
        dest = (torrents_dir / dest_name).resolve()
        if dest.parent != torrents_dir.resolve():
            return {"valid": False}
        dest.write_bytes(data)

    csv_row = _find_csv_row_for_topic(topic_id, cfg) if topic_id else None
    expected_item_id = csv_row.item_id if csv_row else stem_safe

    matched_task = db.find_task_for_torrent(topic_id, (expected_item_id, stem_safe))

    if matched_task is not None:
        if matched_task.stage in ("failed", "paused", "skipped"):
            db.retry_task(matched_task.id)
            return {
                "valid": True,
                "saved_name": dest_name,
                "action": "requeued",
                "item_id": matched_task.item_id,
                "title": matched_task.title,
            }
        return {
            "valid": True,
            "saved_name": dest_name,
            "action": "already_queued",
            "item_id": matched_task.item_id,
            "title": matched_task.title,
        }

    if csv_row is not None:
        row = csv_row.model_copy(update={"classification": "ready_verified", "already_completed": False})
    else:
        standalone_id = topic_id or stem_safe
        row = ParsedCsvRow(
            row_number=0,
            certificate_number=stem_safe,
            item_id=stem_safe,
            title=meta.get("name") or stem_safe,
            provider="rutracker",
            source_id=standalone_id,
            source_url=f"https://rutracker.org/forum/viewtopic.php?t={topic_id}" if topic_id else "",
            classification="ready_verified",
            reason="Добавлено из .torrent файла",
        )
    added, _ = db.add_tasks_from_csv([row], skip_already_completed=False)
    return {
        "valid": True,
        "saved_name": dest_name,
        "action": "created" if added else "already_queued",
        "item_id": row.item_id,
        "title": row.title,
    }


_TOPIC_INDEX_LOCK = threading.Lock()
_TOPIC_INDEX_STAMP: tuple[tuple[str, int, int], ...] = ()
_TOPIC_INDEX_MAP: dict[str, ParsedCsvRow] = {}


def _get_topic_csv_index(settings: Any) -> dict[str, ParsedCsvRow]:
    """Cached topic_id -> ParsedCsvRow index across user + built-in CSVs (invalidated by file mtime/size)."""
    global _TOPIC_INDEX_STAMP, _TOPIC_INDEX_MAP
    files: list[Path] = []
    for base in (USER_CSV_DIR, PRESETS_CSV_DIR):
        if base.is_dir():
            files.extend(sorted(base.glob("*.csv")))
    stamp_parts: list[tuple[str, int, int]] = []
    for p in files:
        try:
            st = p.stat()
            stamp_parts.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    stamp = tuple(stamp_parts)
    with _TOPIC_INDEX_LOCK:
        if stamp == _TOPIC_INDEX_STAMP:
            return _TOPIC_INDEX_MAP
        index: dict[str, ParsedCsvRow] = {}
        for p in files:
            try:
                _prev, rows = parse_csv_file(p, settings=settings)
            except Exception:
                continue
            for r in rows:
                if r.source_id and r.source_id not in index:
                    index[r.source_id] = r
        _TOPIC_INDEX_STAMP = stamp
        _TOPIC_INDEX_MAP = index
        return _TOPIC_INDEX_MAP


def _find_csv_row_for_topic(topic_id: str, settings: Any) -> Optional[ParsedCsvRow]:
    """Fast cached lookup of a RuTracker topic_id across user + built-in CSV catalogs."""
    if not topic_id:
        return None
    return _get_topic_csv_index(settings).get(topic_id)


def create_app(
    db_path: Optional[Path] = None,
    vault_dir: Optional[Path] = None,
    torrents_dir: Optional[Path] = None,
) -> FastAPI:
    ws_hub = WebSocketHub()
    db = PipelineDB(db_path=db_path)
    vault = CredentialVault(vault_dir=vault_dir)
    worker = PipelineWorker(db=db, vault=vault, broadcast_cb=ws_hub.broadcast)
    browser_auth = BrowserLoginManager()
    install_state: dict[str, Any] = {"busy": False, "percent": 0.0, "message": "", "error": ""}
    active_torrents_dir = (
        torrents_dir
        if torrents_dir is not None
        else (TORRENTS_DIR if db_path is None else (db_path.parent / "torrents"))
    )
    if db_path is None or torrents_dir is not None:
        _migrate_misplaced_torrents(active_torrents_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await worker.start_background_sync(persistent=True)
        yield
        await browser_auth.shutdown()
        await worker.pause()
        await worker.stop_background_sync()
        db.close()

    app = FastAPI(title="KadroPipeline", version="3.0.0", lifespan=lifespan)
    app.state.db = db
    app.state.vault = vault
    app.state.worker = worker
    app.state.browser_auth = browser_auth
    app.state.torrents_dir = active_torrents_dir

    @app.middleware("http")
    async def disable_cache_middleware(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/") or path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # System & All-in-One Component Installer
    @app.get("/api/system/status")
    async def system_status():
        settings = db.get_settings()
        resolver = BinaryResolver(settings)
        disk_git = _git_version_info()
        saved_torrents_count = (
            len(list(active_torrents_dir.glob("*.torrent"))) if active_torrents_dir.is_dir() else 0
        )
        binaries = resolver.status_dict()
        rpc = Aria2RpcClient.from_env()
        rpc_ok = await asyncio.to_thread(rpc.ping, 1.5) if rpc is not None else False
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
            "bittorrent_rpc": rpc_ok,
            "transcoder_online": bool(hbs.get("transcoder", {}).get("online")) if is_multi else True,
            "stills_online": bool(hbs.get("stills", {}).get("online")) if is_multi else True,
            "parallel_downloads": int(settings.parallel_downloads or 2),
            "heartbeats": hbs,
        }
        return {
            "binaries": binaries,
            "services": services,
            "disks": {
                "disk1": get_disk_usage(settings.disk1_path),
                "disk2": get_disk_usage(settings.disk2_path),
                "disk3": get_disk_usage(settings.disk3_path),
            },
            "queue": worker.state_dict(),
            "vault_backend": vault.backend_name,
            "git_version": STARTUP_GIT_INFO,
            "disk_git_version": disk_git,
            "restart_needed": bool(disk_git.get("commit") != STARTUP_GIT_INFO.get("commit")),
            "saved_torrents_count": saved_torrents_count,
            "components_install": install_state,
            "ffmpeg_install": install_state,
        }

    @app.post("/api/system/shutdown")
    async def api_system_shutdown(request: Request, dry_run: bool = Query(default=False)):
        client_host = request.client.host if request.client else ""
        if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=403, detail="Shutdown разрешён только локально")
        await browser_auth.shutdown()
        await worker.pause()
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

    async def _trigger_install_all() -> dict[str, Any]:
        if install_state["busy"]:
            return {"ok": True, "already_running": True}
        install_state.update(busy=True, percent=1.0, message="Подготовка к установке...", error="")
        loop = asyncio.get_running_loop()

        def _cb(msg: str, pct: float) -> None:
            install_state.update(message=msg, percent=round(pct, 1))
            asyncio.run_coroutine_threadsafe(
                ws_hub.broadcast({"type": "components_install", "state": dict(install_state)}),
                loop,
            )

        async def _runner() -> None:
            try:
                await asyncio.to_thread(install_all_components, _cb)
                install_state.update(busy=False, percent=100.0, message="Все компоненты установлены!", error="")
            except Exception as exc:
                install_state.update(busy=False, error=str(exc), message=f"Ошибка: {exc}")
            await ws_hub.broadcast({"type": "components_install", "state": dict(install_state)})

        asyncio.create_task(_runner())
        return {"ok": True}

    @app.post("/api/system/install-all")
    async def api_install_all():
        return await _trigger_install_all()

    @app.post("/api/system/install-ffmpeg")
    async def api_install_ffmpeg():
        return await _trigger_install_all()

    # Network / VPN
    @app.get("/api/network/vpn")
    async def api_vpn_status():
        return (await check_network_status(db.get_settings())).model_dump()

    @app.post("/api/network/remember-home-ip")
    async def api_remember_home_ip():
        info = await fetch_external_ip_info()
        ip = info.get("ip") or ""
        if not ip:
            raise HTTPException(status_code=503, detail="Не удалось определить текущий внешний IP")
        settings = db.get_settings()
        settings.vpn_home_ip = ip
        db.save_settings(settings)
        return {"home_ip": ip, "settings": settings.model_dump()}

    # Filesystem picker
    @app.get("/api/fs/roots")
    async def api_fs_roots():
        return {"roots": list_system_roots()}

    @app.get("/api/fs/browse")
    async def api_fs_browse(path: str = Query(default="")):
        try:
            return browse_directory(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/fs/mkdir")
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

    # Settings
    @app.get("/api/settings")
    async def api_get_settings():
        return db.get_settings().model_dump()

    @app.put("/api/settings")
    async def api_update_settings(patch: SettingsUpdate):
        current = db.get_settings()
        updated_data = current.model_dump()
        for k, v in patch.model_dump(exclude_none=True).items():
            if k in ("disk1_path", "disk2_path", "disk3_path") and isinstance(v, str) and v.strip():
                v = normalize_runtime_path(v)
            updated_data[k] = v
        updated = current.__class__.model_validate(updated_data)
        db.save_settings(updated)
        return updated.model_dump()

    # Credentials & Cookies
    @app.get("/api/credentials")
    async def api_list_credentials():
        return {"providers": vault.all_summaries(), "backend": vault.backend_name}

    @app.post("/api/credentials/{provider}")
    async def api_save_credentials(provider: str, req: CredentialSaveRequest):
        p = provider.lower().strip()
        current = vault.get(p)
        if req.username:
            current["username"] = req.username.strip()
        if req.password:
            current["password"] = req.password
        if req.api_token:
            current["api_token"] = req.api_token.strip()
        if req.refresh_token:
            current["refresh_token"] = req.refresh_token.strip()
        if req.cookies_raw.strip():
            domain_hint = {"kinopub": "kino.watch", "rutracker": "rutracker.org", "kinogo": "kinogo1.biz"}.get(p, "")
            norm = normalize_cookie_input(req.cookies_raw, default_domain=domain_hint)
            if not norm:
                raise HTTPException(
                    status_code=400,
                    detail="Не удалось распознать формат cookies (поддерживаются Netscape cookies.txt, JSON и строка Cookie:).",
                )
            current["cookies_netscape"] = norm
        if req.extra:
            current.update(req.extra)
        vault.set(p, current)
        return vault.summary(p)

    @app.post("/api/credentials/{provider}/browser-cookies")
    async def api_import_browser_cookies(provider: str, req: BrowserCookieImportRequest):
        p = provider.lower().strip()
        try:
            netscape_text, count = await asyncio.to_thread(
                import_cookies_from_browser, req.browser, p, req.domain_filter
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        vault.update(p, cookies_netscape=netscape_text)
        return {"ok": True, "count": count, "provider": vault.summary(p)}

    @app.post("/api/credentials/{provider}/login")
    async def api_direct_login(provider: str, req: DirectLoginBody):
        p = provider.lower().strip()
        username = req.username.strip()
        password = req.password
        if not username or not password:
            raise HTTPException(status_code=400, detail="Введите логин и пароль.")
        cfg = db.get_settings()
        resolver = BinaryResolver(cfg)
        try:
            if p == "rutracker":
                res = await RuTrackerProvider(cfg, vault, resolver).login_with_password(
                    username, password, base_url=req.login_url.split("/forum/")[0] if "/forum/" in req.login_url else ""
                )
            elif p == "kinopub":
                res = await KinopubProvider(cfg, vault, resolver).login_with_password(
                    username, password, login_url=req.login_url
                )
            else:
                site_url = req.login_url.strip() or PROVIDER_LOGIN_URLS.get(p, "")
                res = await WebHlsProvider(cfg, vault, resolver).login_with_password(
                    site_url, username, password, vault_key=p
                )
        except ProviderAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Ошибка входа: {exc}")

        summary = vault.summary(p)
        await ws_hub.broadcast({"type": "auth_updated", "provider": p, "summary": summary, "message": res.get("message", "")})
        return {**res, "provider": summary}

    @app.post("/api/credentials/{provider}/browser-login/start")
    async def api_browser_login_start(provider: str, req: BrowserLoginBody):
        p = provider.lower().strip()
        login_url = req.login_url.strip() or vault.get(p).get("login_url") or PROVIDER_LOGIN_URLS.get(p, "")

        async def _on_captured(prov: str, count: int, summary: dict[str, Any]) -> None:
            await ws_hub.broadcast(
                {
                    "type": "auth_updated",
                    "provider": prov,
                    "count": count,
                    "summary": summary,
                    "message": f"Вход выполнен! Автоматически сохранено cookies: {count} шт.",
                }
            )

        try:
            status = await browser_auth.start_session(p, login_url, vault, on_captured_cb=_on_captured)
            return {"ok": True, **status}
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/credentials/{provider}/browser-login/finish")
    async def api_browser_login_finish(provider: str, req: BrowserLoginBody):
        p = provider.lower().strip()
        try:
            res = await browser_auth.finish_session(p, vault, custom_domain=req.custom_domain, login_url=req.login_url)
            await ws_hub.broadcast(
                {
                    "type": "auth_updated",
                    "provider": p,
                    "count": res["count"],
                    "summary": res["provider"],
                    "message": res["message"],
                }
            )
            return res
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/credentials/{provider}/browser-login/status")
    async def api_browser_login_status(provider: str):
        return browser_auth.status()

    @app.post("/api/credentials/kinopub/device-code")
    async def api_kinopub_device_code():
        cfg = db.get_settings()
        prov = KinopubProvider(cfg, vault, BinaryResolver(cfg))
        try:
            return await prov.request_device_code()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Не удалось получить код Kinopub: {exc}")

    @app.post("/api/credentials/kinopub/device-poll")
    async def api_kinopub_device_poll():
        cfg = db.get_settings()
        prov = KinopubProvider(cfg, vault, BinaryResolver(cfg))
        try:
            return await prov.poll_device_token()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/credentials/{provider}")
    async def api_delete_credentials(provider: str):
        vault.delete(provider)
        return {"ok": True, "provider": vault.summary(provider)}

    # Built-in + User CSV Catalog API
    @app.get("/api/csv/catalog")
    async def api_csv_catalog():
        return _list_catalog()

    @app.get("/api/csv/workspace-files")
    async def api_csv_workspace_files():
        cat = _list_catalog()
        return {"files": cat["builtin"] + cat["user"]}

    @app.delete("/api/csv/catalog/{filename}")
    async def api_delete_user_csv(filename: str):
        clean_name = Path(filename).name
        if (PRESETS_CSV_DIR / clean_name).is_file() and not (USER_CSV_DIR / clean_name).is_file():
            raise HTTPException(status_code=400, detail="Стартовый встроенный CSV нельзя удалить.")
        target = (USER_CSV_DIR / clean_name).resolve()
        if target.parent != USER_CSV_DIR.resolve() or not target.is_file():
            raise HTTPException(status_code=404, detail="Пользовательский CSV не найден.")
        target.unlink()
        return {"ok": True, "catalog": _list_catalog()}

    @app.post("/api/csv/preview")
    async def api_csv_preview(
        file: Optional[UploadFile] = File(default=None),
        catalog_file: Optional[str] = Form(default=None),
        catalog_source: str = Form(default=""),
        workspace_file: Optional[str] = Form(default=None),
        save_to_library: bool = Form(default=True),
    ):
        cfg = db.get_settings()
        saved_name = ""
        if file is not None:
            raw = await file.read()
            fname = file.filename or "upload.csv"
            try:
                preview, _ = parse_csv_bytes(raw, filename=fname, settings=cfg)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if save_to_library:
                saved_name = _save_uploaded_csv(fname, raw)
                preview.filename = saved_name
            result = preview.model_dump()
            if saved_name:
                result["saved_to_library"] = saved_name
            return result
        target_name = catalog_file or workspace_file
        if target_name:
            target, _kind = _safe_csv_path(target_name, source=catalog_source)
            try:
                preview, _ = parse_csv_file(target, settings=cfg)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return preview.model_dump()
        raise HTTPException(status_code=400, detail="Передайте CSV файл или выберите его из каталога")

    @app.post("/api/csv/import")
    async def api_csv_import(
        file: Optional[UploadFile] = File(default=None),
        catalog_file: Optional[str] = Form(default=None),
        catalog_source: str = Form(default=""),
        workspace_file: Optional[str] = Form(default=None),
        include_needs_check: bool = Form(default=True),
        skip_already_completed: bool = Form(default=True),
        save_to_library: bool = Form(default=True),
    ):
        cfg = db.get_settings()
        if file is not None:
            raw = await file.read()
            fname = file.filename or "upload.csv"
            try:
                preview, rows = parse_csv_bytes(raw, filename=fname, settings=cfg)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if save_to_library:
                fname = _save_uploaded_csv(fname, raw)
                preview.filename = fname
        elif catalog_file or workspace_file:
            target, _kind = _safe_csv_path(catalog_file or workspace_file or "", source=catalog_source)
            fname = target.name
            try:
                preview, rows = parse_csv_file(target, settings=cfg)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        else:
            raise HTTPException(status_code=400, detail="Не указан CSV файл для импорта")

        allowed = {"ready_verified"}
        if include_needs_check:
            allowed.add("ready_needs_check")
        selected = [r for r in rows if r.classification in allowed]
        batch_id = db.create_batch(fname, preview.detected_schema, preview.total_rows, len(selected))
        added, skipped = db.add_tasks_from_csv(selected, batch_id=batch_id, skip_already_completed=skip_already_completed)
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {
            "ok": True,
            "batch_id": batch_id,
            "filename": fname,
            "added": added,
            "skipped": skipped,
            "counts": db.task_counts(),
            "preview_counts": preview.counts,
            "catalog": _list_catalog(),
        }

    @app.post("/api/csv/import-all-presets")
    async def api_csv_import_all_presets(
        include_needs_check: bool = Form(default=True),
        skip_already_completed: bool = Form(default=True),
    ):
        cfg = db.get_settings()
        allowed = {"ready_verified"}
        if include_needs_check:
            allowed.add("ready_needs_check")
        total_added = 0
        total_skipped = 0
        imported_files: list[str] = []
        if PRESETS_CSV_DIR.is_dir():
            for p in sorted(PRESETS_CSV_DIR.glob("*.csv")):
                if p.name.startswith("0_Тестовый_"):
                    continue
                preview, rows = parse_csv_file(p, settings=cfg)
                selected = [r for r in rows if r.classification in allowed]
                batch_id = db.create_batch(p.name, preview.detected_schema, preview.total_rows, len(selected))
                added, skipped = db.add_tasks_from_csv(
                    selected, batch_id=batch_id, skip_already_completed=skip_already_completed
                )
                total_added += added
                total_skipped += skipped
                imported_files.append(p.name)
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {
            "ok": True,
            "files": imported_files,
            "added": total_added,
            "skipped": total_skipped,
            "counts": db.task_counts(),
        }

    @app.post("/api/stills/flatten-disk3")
    async def api_flatten_disk3():
        cfg = db.get_settings()
        d3_str = normalize_runtime_path(cfg.disk3_path)
        if not d3_str:
            raise HTTPException(status_code=400, detail="Сначала выберите Диск 3 в Шаге 1.")
        result = await asyncio.to_thread(
            flatten_all_disk3_dirs,
            Path(d3_str),
            cfg.stills_contact_sheets,
        )
        return result

    @app.post("/api/test-dataset/generate")
    async def api_generate_test_dataset(duration_sec: float = Query(default=6.0, ge=3.0, le=15.0)):
        cfg = db.get_settings()
        d1_str = normalize_runtime_path(cfg.disk1_path)
        if not d1_str:
            raise HTTPException(status_code=400, detail="Сначала выберите Диск 1 в Шаге 1.")
        resolver = BinaryResolver(cfg)
        if not resolver.ffmpeg or not resolver.ffprobe:
            raise HTTPException(
                status_code=400,
                detail="FFmpeg/FFprobe не найдены. Нажмите «Установить» в шапке.",
            )
        try:
            files_meta, rows = await asyncio.to_thread(
                generate_local_test_dataset,
                Path(d1_str),
                resolver,
                duration_sec,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Ошибка генерации тестового набора: {exc}")

        added = 0
        requeued = 0
        for r in rows:
            existing = db.get_task_by_item_id(r.item_id)
            if existing is not None:
                db.update_task(
                    existing.id,
                    stage="queued",
                    download_progress=100.0,
                    transcode_progress=0.0,
                    stills_progress=0.0,
                    error="",
                    retries=0,
                    source_deleted=False,
                    message=r.reason,
                )
                requeued += 1
            else:
                a, _ = db.add_tasks_from_csv([r], skip_already_completed=False)
                added += a

        total_mb = round(sum(float(f["size_mb"]) for f in files_meta), 2)
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {
            "ok": True,
            "disk1_path": d1_str,
            "total_size_mb": total_mb,
            "count": len(files_meta),
            "added": added,
            "requeued": requeued,
            "files": files_meta,
            "counts": db.task_counts(),
        }

    # Batch .torrent file upload (auto-matches preset/user CSV rows by topic_id or creates standalone task)
    @app.post("/api/torrents/upload")
    async def api_torrents_upload(files: list[UploadFile] = File(...)):
        cfg = db.get_settings()
        saved: list[str] = []
        items: list[dict[str, Any]] = []
        requeued = 0
        created = 0
        already_queued = 0
        invalid = 0

        for uf in files:
            raw_name = Path(uf.filename or "upload.torrent").name
            data = await uf.read()
            res = _ingest_single_torrent(raw_name, data, db, cfg, active_torrents_dir, save_file=True)
            if not res.get("valid"):
                invalid += 1
                continue
            saved.append(res["saved_name"])
            items.append({"item_id": res["item_id"], "title": res["title"], "action": res["action"]})
            if res["action"] == "created":
                created += 1
            elif res["action"] == "requeued":
                requeued += 1
            elif res["action"] == "already_queued":
                already_queued += 1

        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {
            "ok": True,
            "saved": saved,
            "requeued": requeued,
            "created": created,
            "already_queued": already_queued,
            "invalid": invalid,
            "items": items,
            "counts": db.task_counts(),
        }

    @app.post("/api/torrents/sync")
    async def api_torrents_sync():
        cfg = db.get_settings()
        scanned = 0
        created = 0
        requeued = 0
        already_queued = 0
        items: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        if active_torrents_dir.is_dir():
            for p in sorted(active_torrents_dir.glob("*.torrent")):
                try:
                    data = p.read_bytes()
                except OSError:
                    continue
                if not is_torrent_bytes(data):
                    continue
                scanned += 1
                meta = extract_torrent_metadata(data, p.name)
                dedup_key = meta.get("topic_id") or hashlib.sha1(data).hexdigest()
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                res = _ingest_single_torrent(p.name, data, db, cfg, active_torrents_dir, save_file=False)
                if not res.get("valid"):
                    continue
                items.append({"item_id": res["item_id"], "title": res["title"], "action": res["action"]})
                if res["action"] == "created":
                    created += 1
                elif res["action"] == "requeued":
                    requeued += 1
                elif res["action"] == "already_queued":
                    already_queued += 1

        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {
            "ok": True,
            "scanned": scanned,
            "created": created,
            "requeued": requeued,
            "already_queued": already_queued,
            "items": items,
            "counts": db.task_counts(),
        }

    # Tasks & Queue controls
    @app.get("/api/tasks")
    async def api_list_tasks(
        stage: str = Query(default="all"),
        search: str = Query(default=""),
        limit: int = Query(default=500, ge=1, le=2000),
        offset: int = Query(default=0, ge=0),
    ):
        tasks = db.list_tasks(stage=stage, search=search, limit=limit, offset=offset)
        return {
            "tasks": [t.model_dump() for t in tasks],
            "counts": db.task_counts(),
            "queue": worker.state_dict(),
        }

    @app.get("/api/tasks/{task_id}/logs")
    async def api_task_logs(task_id: int):
        task = db.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        return {"task": task.model_dump(), "logs": db.get_logs(task_id)}

    @app.post("/api/tasks/{task_id}/retry")
    async def api_retry_task(task_id: int):
        task = db.retry_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        await ws_hub.broadcast({"type": "task_updated", "task": task.model_dump()})
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return task.model_dump()

    @app.post("/api/tasks/{task_id}/skip")
    async def api_skip_task(task_id: int):
        task = db.update_task(task_id, stage="skipped", message="Пропущено вручную")
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        await ws_hub.broadcast({"type": "task_updated", "task": task.model_dump()})
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return task.model_dump()

    @app.delete("/api/tasks/{task_id}")
    async def api_delete_task(task_id: int):
        ok = db.delete_task(task_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {"ok": True}

    @app.post("/api/queue/start")
    async def api_queue_start():
        await worker.start()
        return {"ok": True, "queue": worker.state_dict()}

    @app.post("/api/queue/pause")
    async def api_queue_pause():
        await worker.pause()
        return {"ok": True, "queue": worker.state_dict()}

    @app.post("/api/queue/retry-failed")
    async def api_queue_retry_failed():
        count = db.retry_all_failed()
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {"ok": True, "retried": count, "counts": db.task_counts()}

    @app.post("/api/queue/clear-completed")
    async def api_queue_clear_completed():
        count = db.clear_completed()
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {"ok": True, "removed": count, "counts": db.task_counts()}

    @app.post("/api/queue/clear-all")
    async def api_queue_clear_all():
        await worker.pause()
        count = db.clear_all_tasks()
        await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
        return {"ok": True, "removed": count, "counts": db.task_counts()}

    # WebSocket live updates
    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        await ws_hub.connect(ws)
        try:
            await ws.send_text(json.dumps({"type": "queue_state", "state": worker.state_dict()}, ensure_ascii=False))
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            ws_hub.disconnect(ws)
        except Exception:
            ws_hub.disconnect(ws)

    # Static SPA
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        index_file = STATIC_DIR / "index.html"
        if index_file.is_file():
            return FileResponse(str(index_file))
        return JSONResponse({"status": "KadroPipeline API running"})

    return app


_default_app: Optional[FastAPI] = None


def __getattr__(name: str) -> Any:
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
