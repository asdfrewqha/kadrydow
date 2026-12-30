"""Kinopub official API (OAuth2 Device Flow + token) with SDR video+audio download & series support."""
from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any, Optional

import httpx

from app.models import TaskRecord
from app.providers.base import (
    DownloadProvider,
    ProgressCb,
    ProviderAuthError,
    ProviderError,
    ResolvedMediaItem,
)
from app.providers.web_hls import WebHlsProvider, download_direct_http
from app.security import cookies_netscape_to_dict, httpx_jar_to_netscape

# Official Kinopub OAuth public device client credentials (user pairs own account via device code)
DEFAULT_CLIENT_ID = "xbmc"
DEFAULT_CLIENT_SECRET = "cgg3gtifu46urtfp2zp1nqtba0k2ezxh"


def _extract_item_id(task: TaskRecord) -> str:
    if task.source_id and task.source_id.isdigit():
        return task.source_id
    for pat in (r"/item/view/(\d+)", r"/view/(\d+)", r"/item/(\d+)"):
        m = re.search(pat, task.source_url or "")
        if m:
            return m.group(1)
    raise ProviderError("Не удалось определить Kinopub ID из ссылки", retryable=False)


def _pick_sdr_stream(video_obj: dict[str, Any], prefer_sdr: bool = True) -> tuple[str, bool, str]:
    """Select best SDR stream (with audio) from Kinopub video entry."""
    files = list(video_obj.get("files") or [])
    if not files:
        raise ProviderError("В карточке Kinopub нет доступных видеопотоков", retryable=False)

    def _quality_rank(f: dict[str, Any]) -> int:
        q = str(f.get("quality") or "").lower()
        h = int(f.get("h") or 0)
        if "1080" in q or h == 1080:
            return 100
        if "720" in q or h == 720:
            return 80
        if "480" in q or h == 480:
            return 60
        if "2160" in q or "4k" in q or h >= 2160:
            return 40
        return 50

    def _is_hdr_file(f: dict[str, Any]) -> bool:
        txt = (str(f.get("quality") or "") + " " + str(f.get("codec") or "")).lower()
        return any(tok in txt for tok in ("hdr", "dovi", "dolby", "hevc 10", "2160"))

    candidates = files
    if prefer_sdr:
        sdr_only = [f for f in files if not _is_hdr_file(f)]
        if sdr_only:
            candidates = sdr_only

    candidates.sort(key=_quality_rank, reverse=True)
    chosen = candidates[0]
    url_map = chosen.get("url") or {}
    if isinstance(url_map, dict):
        if url_map.get("http"):
            return str(url_map["http"]), False, str(chosen.get("quality") or "")
        if url_map.get("hls4"):
            return str(url_map["hls4"]), True, str(chosen.get("quality") or "")
        if url_map.get("hls"):
            return str(url_map["hls"]), True, str(chosen.get("quality") or "")
    raise ProviderError("Не найден прямой HTTP/HLS поток у выбранного качества Kinopub", retryable=False)


class KinopubProvider(DownloadProvider):
    name = "kinopub"

    def _client_creds(self) -> tuple[str, str]:
        creds = self.vault.get("kinopub")
        return (
            str(creds.get("client_id") or DEFAULT_CLIENT_ID),
            str(creds.get("client_secret") or DEFAULT_CLIENT_SECRET),
        )

    async def request_device_code(self) -> dict[str, Any]:
        api = self.settings.kinopub_api_url.rstrip("/")
        cid, csec = self._client_creds()
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.post(
                f"{api}/oauth2/device",
                data={
                    "grant_type": "device_code",
                    "client_id": cid,
                    "client_secret": csec,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            self.vault.update(
                "kinopub",
                device_code=data.get("code", ""),
                user_code=data.get("user_code", ""),
                verification_uri=data.get("verification_uri", ""),
            )
            return {
                "user_code": data.get("user_code", ""),
                "verification_uri": data.get("verification_uri", "https://kino.watch/device"),
                "expires_in": data.get("expires_in", 300),
                "interval": data.get("interval", 5),
            }

    async def poll_device_token(self) -> dict[str, Any]:
        creds = self.vault.get("kinopub")
        device_code = creds.get("device_code") or ""
        if not device_code:
            raise ProviderAuthError("Сначала запросите код привязки устройства Kinopub.")
        api = self.settings.kinopub_api_url.rstrip("/")
        cid, csec = self._client_creds()
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.post(
                f"{api}/oauth2/device",
                data={
                    "grant_type": "device_token",
                    "client_id": cid,
                    "client_secret": csec,
                    "code": device_code,
                },
            )
            data = resp.json()
            if resp.status_code == 200 and data.get("access_token"):
                self.vault.update(
                    "kinopub",
                    api_token=data["access_token"],
                    refresh_token=data.get("refresh_token", ""),
                    device_code="",
                )
                return {"authorized": True}
            err = str(data.get("error") or data.get("message") or "authorization_pending")
            return {"authorized": False, "status": err}

    async def _refresh_token(self) -> str:
        creds = self.vault.get("kinopub")
        refresh = creds.get("refresh_token") or ""
        if not refresh:
            raise ProviderAuthError("Токен Kinopub истёк. Привяжите устройство заново в разделе «Площадки и вход».")
        api = self.settings.kinopub_api_url.rstrip("/")
        cid, csec = self._client_creds()
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.post(
                f"{api}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": cid,
                    "client_secret": csec,
                    "refresh_token": refresh,
                },
            )
            if resp.status_code != 200:
                raise ProviderAuthError("Не удалось обновить токен Kinopub. Повторите вход.")
            data = resp.json()
            token = str(data.get("access_token") or "")
            if not token:
                raise ProviderAuthError("Пустой токен при обновлении сессии Kinopub.")
            self.vault.update("kinopub", api_token=token, refresh_token=data.get("refresh_token", refresh))
            return token

    async def _api_get(self, path: str) -> dict[str, Any]:
        creds = self.vault.get("kinopub")
        token = creds.get("api_token") or ""
        if not token:
            raise ProviderAuthError("Kinopub не авторизован. Введите API-токен или привяжите устройство по коду.")
        api = self.settings.kinopub_api_url.rstrip("/")
        async with httpx.AsyncClient(trust_env=True, timeout=25.0) as client:
            resp = await client.get(f"{api}{path}", headers={"Authorization": f"Bearer {token}"})
            if resp.status_code == 401:
                token = await self._refresh_token()
                resp = await client.get(f"{api}{path}", headers={"Authorization": f"Bearer {token}"})
            if resp.status_code in (401, 403):
                raise ProviderAuthError("Доступ к Kinopub API отклонён (401/403). Проверьте подписку/токен.")
            resp.raise_for_status()
            return resp.json()

    async def login_with_password(self, username: str, password: str, login_url: str = "") -> dict[str, Any]:
        """Try Kinopub OAuth2 password grant, falling back to kino.watch CSRF web form login."""
        api = self.settings.kinopub_api_url.rstrip("/")
        web_login = (login_url or "https://kino.watch/user/login").strip()

        # 1. Try OAuth2 password grant
        cid, csec = self._client_creds()
        try:
            async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
                resp = await client.post(
                    f"{api}/oauth2/token",
                    data={
                        "grant_type": "password",
                        "client_id": cid,
                        "client_secret": csec,
                        "username": username,
                        "password": password,
                    },
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("access_token"):
                        self.vault.update(
                            "kinopub",
                            username=username,
                            password=password,
                            api_token=data["access_token"],
                            refresh_token=data.get("refresh_token", ""),
                        )
                        return {"ok": True, "mode": "api_token", "message": "Вход в Kinopub выполнен (API-токен получен)!"}
        except Exception:
            pass

        # 2. Fallback: kino.watch CSRF web form login
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0, trust_env=True, headers=headers) as client:
            init = await client.get(web_login)
            low = init.text.lower()
            if any(m in low for m in ("cf-turnstile", "g-recaptcha", "hcaptcha", "verify you are human")):
                raise ProviderAuthError(
                    "Kinopub защищён капчей. Используйте «Привязку устройства по коду» или «🌐 Открыть окно входа»."
                )
            csrf_match = re.search(
                r'name=["\'](_csrf(?:-frontend)?)["\'][^>]*value=["\']([^"\']+)["\']',
                init.text,
                re.IGNORECASE,
            )
            form_data: dict[str, str] = {
                "LoginForm[login]": username,
                "LoginForm[password]": password,
                "LoginForm[rememberMe]": "1",
            }
            if csrf_match:
                form_data[csrf_match.group(1)] = csrf_match.group(2)

            await client.post(web_login, data=form_data, headers={"Referer": web_login})
            netscape_text, count = httpx_jar_to_netscape(client.cookies.jar, "kino")
            ck_dict = cookies_netscape_to_dict(netscape_text)
            if not any(k in ck_dict for k in ("_identity", "_identity-frontend")):
                raise ProviderAuthError(
                    "Kinopub не принял логин/пароль. Рекомендуется «Привязка устройства по коду» или «🌐 Открыть окно входа»."
                )
            self.vault.update(
                "kinopub",
                username=username,
                password=password,
                login_url=web_login,
                cookies_netscape=netscape_text,
            )
            return {
                "ok": True,
                "mode": "cookies",
                "cookie_count": count,
                "message": f"Вход на kino.watch выполнен! Сохранено cookies: {count} шт.",
            }

    async def resolve(self, task: TaskRecord) -> list[ResolvedMediaItem]:
        creds = self.vault.get("kinopub")
        if not creds.get("api_token") and not creds.get("cookies_netscape"):
            if creds.get("username") and creds.get("password"):
                await self.login_with_password(creds["username"], creds["password"])
                creds = self.vault.get("kinopub")
        if not creds.get("api_token") and creds.get("cookies_netscape"):
            return await WebHlsProvider(self.settings, self.vault, self.resolver).resolve(task)

        kp_id = _extract_item_id(task)
        payload = await self._api_get(f"/v1/items/{kp_id}")
        item = payload.get("item") or {}
        if not item:
            raise ProviderError(f"Kinopub не вернул данные для ID {kp_id}", retryable=False)

        # Movie
        if item.get("videos"):
            video = item["videos"][0]
            url, is_hls, quality = _pick_sdr_stream(video, prefer_sdr=self.settings.prefer_sdr)
            return [
                ResolvedMediaItem(
                    item_id=task.item_id,
                    title=task.title,
                    download_url=url,
                    ext=".mp4",
                    is_hls=is_hls,
                    meta={"quality": quality, "vault_key": "kinopub"},
                )
            ]

        # Series: expand seasons/episodes into {cert_id}_s01e01
        seasons = item.get("seasons") or []
        results: list[ResolvedMediaItem] = []
        for season_obj in seasons:
            snum = int(season_obj.get("number") or 1)
            for ep_obj in season_obj.get("episodes") or []:
                enum = int(ep_obj.get("number") or 1)
                if task.season is not None and task.episode is not None:
                    if snum != task.season or enum != task.episode:
                        continue
                url, is_hls, quality = _pick_sdr_stream(ep_obj, prefer_sdr=self.settings.prefer_sdr)
                ep_item_id = f"{task.certificate_number}_s{snum:02d}e{enum:02d}"
                results.append(
                    ResolvedMediaItem(
                        item_id=ep_item_id,
                        title=f"{task.title} — S{snum:02d}E{enum:02d}",
                        season=snum,
                        episode=enum,
                        download_url=url,
                        ext=".mp4",
                        is_hls=is_hls,
                        meta={"quality": quality, "vault_key": "kinopub"},
                    )
                )

        if not results:
            raise ProviderError(f"В Kinopub ID {kp_id} не найдено доступных серий/видеопотоков", retryable=False)
        return results

    def download_item(
        self,
        item: ResolvedMediaItem,
        dest_dir: Path,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / f"{item.item_id}.mp4"
        if item.is_hls:
            return WebHlsProvider(self.settings, self.vault, self.resolver).download_with_ytdlp(
                item.download_url,
                dest_file,
                vkey="kinopub",
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                extra_headers=item.headers,
            )
        return download_direct_http(
            item.download_url,
            dest_file,
            headers=item.headers,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            timeout_seconds=int(self.settings.download_timeout_seconds or 1800),
            stall_timeout_seconds=int(self.settings.stall_timeout_seconds or 180),
        )
