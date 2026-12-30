"""Shared FastAPI state dependencies for API routers."""
from __future__ import annotations

from pathlib import Path

from fastapi import Request

from app.browser_auth import BrowserLoginManager
from app.db import PipelineDB
from app.security import CredentialVault
from app.services.system_service import ComponentInstallManager
from app.services.ws_hub import WebSocketHub
from app.worker import PipelineWorker


def get_db(request: Request) -> PipelineDB:
    return request.app.state.db


def get_vault(request: Request) -> CredentialVault:
    return request.app.state.vault


def get_worker(request: Request) -> PipelineWorker:
    return request.app.state.worker


def get_ws_hub(request: Request) -> WebSocketHub:
    return request.app.state.ws_hub


def get_browser_auth(request: Request) -> BrowserLoginManager:
    return request.app.state.browser_auth


def get_installer(request: Request) -> ComponentInstallManager:
    return request.app.state.installer


def get_torrents_dir(request: Request) -> Path:
    return request.app.state.torrents_dir
