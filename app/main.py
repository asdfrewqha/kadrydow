"""FastAPI application factory assembling modular routers, WebSocket hub, and static SPA."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import auth, catalog, system, tasks
from app.browser_auth import BrowserLoginManager
from app.config import APP_ROOT, PRESETS_CSV_DIR, STATIC_DIR, TORRENTS_DIR, USER_CSV_DIR
from app.db import PipelineDB
from app.models import BrowserLoginBody, DirectLoginBody
from app.security import CredentialVault
from app.services.catalog_service import migrate_misplaced_torrents
from app.services.system_service import STARTUP_GIT_INFO, ComponentInstallManager
from app.services.ws_hub import WebSocketHub
from app.worker import PipelineWorker

__all__ = [
    "APP_ROOT",
    "PRESETS_CSV_DIR",
    "STATIC_DIR",
    "TORRENTS_DIR",
    "USER_CSV_DIR",
    "STARTUP_GIT_INFO",
    "BrowserLoginBody",
    "DirectLoginBody",
    "WebSocketHub",
    "create_app",
]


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
    installer = ComponentInstallManager()
    active_torrents_dir = (
        torrents_dir
        if torrents_dir is not None
        else (TORRENTS_DIR if db_path is None else (db_path.parent / "torrents"))
    )
    if db_path is None or torrents_dir is not None:
        migrate_misplaced_torrents(active_torrents_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await worker.start_background_sync(persistent=True)
        yield
        await browser_auth.shutdown()
        await worker.pause()
        await worker.stop_background_sync()
        db.close()

    app = FastAPI(title="KadroPipeline", version="3.1.0", lifespan=lifespan)
    app.state.db = db
    app.state.vault = vault
    app.state.worker = worker
    app.state.ws_hub = ws_hub
    app.state.browser_auth = browser_auth
    app.state.installer = installer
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

    app.include_router(system.router)
    app.include_router(auth.router)
    app.include_router(catalog.router)
    app.include_router(tasks.router)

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
