"""Provider credentials, cookies, direct login, browser auth, and Kinopub OAuth routes."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.api.deps import get_browser_auth, get_db, get_vault, get_ws_hub
from app.config import BinaryResolver
from app.models import (
    BrowserCookieImportRequest,
    BrowserLoginBody,
    CredentialSaveRequest,
    DirectLoginBody,
)
from app.providers.base import ProviderAuthError
from app.providers.kinopub import KinopubProvider
from app.providers.torrent_rt import RuTrackerProvider
from app.providers.web_hls import WebHlsProvider
from app.security import PROVIDER_LOGIN_URLS, import_cookies_from_browser, normalize_cookie_input

router = APIRouter()


@router.get("/api/credentials")
async def api_list_credentials(request: Request):
    vault = get_vault(request)
    return {"providers": vault.all_summaries(), "backend": vault.backend_name}


@router.post("/api/credentials/{provider}")
async def api_save_credentials(request: Request, provider: str, req: CredentialSaveRequest):
    vault = get_vault(request)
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


@router.post("/api/credentials/{provider}/browser-cookies")
async def api_import_browser_cookies(request: Request, provider: str, req: BrowserCookieImportRequest):
    vault = get_vault(request)
    p = provider.lower().strip()
    try:
        netscape_text, count = await asyncio.to_thread(
            import_cookies_from_browser, req.browser, p, req.domain_filter
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    vault.update(p, cookies_netscape=netscape_text)
    return {"ok": True, "count": count, "provider": vault.summary(p)}


@router.post("/api/credentials/{provider}/login")
async def api_direct_login(request: Request, provider: str, req: DirectLoginBody):
    db = get_db(request)
    vault = get_vault(request)
    ws_hub = get_ws_hub(request)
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


@router.post("/api/credentials/{provider}/browser-login/start")
async def api_browser_login_start(request: Request, provider: str, req: BrowserLoginBody):
    vault = get_vault(request)
    ws_hub = get_ws_hub(request)
    browser_auth = get_browser_auth(request)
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


@router.post("/api/credentials/{provider}/browser-login/finish")
async def api_browser_login_finish(request: Request, provider: str, req: BrowserLoginBody):
    vault = get_vault(request)
    ws_hub = get_ws_hub(request)
    browser_auth = get_browser_auth(request)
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


@router.get("/api/credentials/{provider}/browser-login/status")
async def api_browser_login_status(request: Request, provider: str):
    return get_browser_auth(request).status()


@router.post("/api/credentials/kinopub/device-code")
async def api_kinopub_device_code(request: Request):
    cfg = get_db(request).get_settings()
    prov = KinopubProvider(cfg, get_vault(request), BinaryResolver(cfg))
    try:
        return await prov.request_device_code()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Не удалось получить код Kinopub: {exc}")


@router.post("/api/credentials/kinopub/device-poll")
async def api_kinopub_device_poll(request: Request):
    cfg = get_db(request).get_settings()
    prov = KinopubProvider(cfg, get_vault(request), BinaryResolver(cfg))
    try:
        return await prov.poll_device_token()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/api/credentials/{provider}")
async def api_delete_credentials(request: Request, provider: str):
    vault = get_vault(request)
    vault.delete(provider)
    return {"ok": True, "provider": vault.summary(provider)}
