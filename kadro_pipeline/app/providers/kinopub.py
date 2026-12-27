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

# Official Kinopub OAuth public device client credentials (user pairs own account via device code)
DEFAULT_CLIENT_ID = "xbmc"
DEFAULT_CLIENT_SECRET = "cgg3gtcsazuzazjczagsbxcpbmzduld"


def _extract_item_id(task: TaskRecord) -> str:
    if task.source_id and task.source_id.isdigit():
        return task.source_id
    m = re.search(r"/view/(\d+)", task.source_url or "")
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

    async def request_device_code(self) -> dict[str, Any]:
        api = self.settings.kinopub_api_url.rstrip("/")
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.post(
                f"{api}/oauth2/device",
                data={
                    "grant_type": "device_code",
                    "client_id": DEFAULT_CLIENT_ID,
                    "client_secret": DEFAULT_CLIENT_SECRET,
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
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.post(
                f"{api}/oauth2/device",
                data={
                    "grant_type": "device_token",
                    "client_id": DEFAULT_CLIENT_ID,
                    "client_secret": DEFAULT_CLIENT_SECRET,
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
        async with httpx.AsyncClient(trust_env=True, timeout=15.0) as client:
            resp = await client.post(
                f"{api}/oauth2/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": DEFAULT_CLIENT_ID,
                    "client_secret": DEFAULT_CLIENT_SECRET,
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

    async def resolve(self, task: TaskRecord) -> list[ResolvedMediaItem]:
        creds = self.vault.get("kinopub")
        if not creds.get("api_token") and creds.get("cookies_netscape"):
            # Fallback to browser-cookie web/HLS extraction when only cookies were supplied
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
            timeout_seconds=self.settings.download_timeout_seconds,
        )
