"""JSON-RPC client for the dedicated `kadro-bittorrent` (aria2c --enable-rpc) container."""
from __future__ import annotations

import base64
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from app.providers.base import ProgressCb, ProviderError


class Aria2RpcClient:
    """Thin synchronous client for aria2c JSON-RPC 2.0 with strict stall & total timeouts."""

    def __init__(
        self,
        rpc_url: str,
        secret: str = "kadro_local_rpc",
        request_timeout: float = 10.0,
        poll_interval: float = 0.8,
    ):
        self.rpc_url = rpc_url.strip()
        self.secret = secret
        self.request_timeout = request_timeout
        self.poll_interval = poll_interval
        self._seq = 0
        self._seq_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> Optional["Aria2RpcClient"]:
        url = (os.environ.get("ARIA2_RPC_URL") or "").strip()
        if not url:
            return None
        secret = os.environ.get("ARIA2_RPC_SECRET", "kadro_local_rpc")
        return cls(rpc_url=url, secret=secret)

    def _next_id(self) -> str:
        with self._seq_lock:
            self._seq += 1
            return f"kadro-{self._seq}"

    def _call(self, method: str, params: Optional[list[Any]] = None, timeout: Optional[float] = None) -> Any:
        full_params: list[Any] = []
        if self.secret:
            full_params.append(f"token:{self.secret}")
        if params:
            full_params.extend(params)
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": full_params,
        }
        req_to = timeout if timeout is not None else self.request_timeout
        # Bypass host HTTP/VPN proxy for container-internal JSON-RPC traffic
        with httpx.Client(timeout=httpx.Timeout(req_to, connect=min(4.0, req_to)), trust_env=False) as client:
            resp = client.post(self.rpc_url, json=payload)
            resp.raise_for_status()
            body = resp.json()
        if "error" in body and body["error"]:
            err = body["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ProviderError(f"aria2 RPC ({method}): {msg}")
        return body.get("result")

    def ping(self, timeout: float = 2.0) -> bool:
        try:
            ver = self._call("aria2.getVersion", timeout=timeout)
            return isinstance(ver, dict) and bool(ver.get("version"))
        except Exception:
            return False

    def force_remove(self, gid: str) -> None:
        if not gid:
            return
        for method in ("aria2.forceRemove", "aria2.removeDownloadResult"):
            try:
                self._call(method, [gid], timeout=4.0)
            except Exception:
                pass

    def _poll_until_done(
        self,
        gid: str,
        progress_cb: ProgressCb,
        cancel_event: Optional[threading.Event],
        timeout_seconds: int,
        stall_timeout_seconds: int,
        label: str = "Торрент (aria2 RPC)",
        metadata_mode: bool = False,
    ) -> dict[str, Any]:
        fields = [
            "gid",
            "status",
            "completedLength",
            "totalLength",
            "downloadSpeed",
            "connections",
            "numSeeders",
            "errorCode",
            "errorMessage",
            "followedBy",
        ]
        now = time.monotonic()
        deadline = now + max(1.0, float(timeout_seconds))
        last_progress_ts = now
        last_completed = -1
        current_gid = gid

        while True:
            if cancel_event and cancel_event.is_set():
                self.force_remove(current_gid)
                raise InterruptedError("Загрузка торрента остановлена пользователем")

            now = time.monotonic()
            if now > deadline:
                self.force_remove(current_gid)
                raise ProviderError(
                    f"Превышен таймаут {label} ({timeout_seconds} с) — задача остановлена."
                )

            st = self._call("aria2.tellStatus", [current_gid, fields])
            status = str(st.get("status") or "").lower()
            completed = int(st.get("completedLength") or 0)
            total = int(st.get("totalLength") or 0)
            speed = int(st.get("downloadSpeed") or 0)
            conns = int(st.get("connections") or 0)
            seeders = int(st.get("numSeeders") or 0)

            if status == "complete":
                followed = st.get("followedBy") or []
                if not metadata_mode and followed:
                    current_gid = str(followed[0])
                    last_progress_ts = time.monotonic()
                    continue
                return st

            if status == "error":
                code = st.get("errorCode") or "?"
                msg = st.get("errorMessage") or "неизвестная ошибка"
                self.force_remove(current_gid)
                raise ProviderError(f"{label} завершился с ошибкой ({code}): {msg}")

            if status == "removed":
                raise ProviderError(f"{label}: загрузка была отменена или удалена")

            if completed > last_completed:
                last_completed = completed
                last_progress_ts = now
            elif speed > 0 or (metadata_mode and conns > 0):
                last_progress_ts = now
            elif (now - last_progress_ts) > max(1.0, float(stall_timeout_seconds)):
                self.force_remove(current_gid)
                raise ProviderError(
                    f"Загрузка {label} зависла без прогресса ({stall_timeout_seconds} с, скорость 0 Б/с, пиров: {conns})."
                )

            if progress_cb and not metadata_mode:
                pct = (completed / total * 100.0) if total > 0 else 0.0
                spd_mb = speed / (1024 * 1024)
                spd_txt = f"{spd_mb:.1f} МБ/с" if spd_mb >= 0.1 else f"{speed / 1024:.0f} КБ/с"
                progress_cb(
                    min(98.0, pct),
                    f"{label}: {pct:.0f}% · {spd_txt} (пиров: {conns}, сидов: {seeders})",
                )

            time.sleep(self.poll_interval)

    def download_torrent(
        self,
        torrent_bytes: bytes,
        dl_dir: Path,
        file_indices: Optional[list[int]] = None,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
        timeout_seconds: int = 1800,
        stall_timeout_seconds: int = 180,
    ) -> None:
        dl_dir.mkdir(parents=True, exist_ok=True)
        options: dict[str, str] = {
            "dir": str(dl_dir),
            "seed-time": "0",
            "file-allocation": "none",
            "allow-overwrite": "true",
            "auto-file-renaming": "false",
            "continue": "true",
        }
        if file_indices:
            options["select-file"] = ",".join(str(i) for i in file_indices)
        b64 = base64.b64encode(torrent_bytes).decode("ascii")
        gid = str(self._call("aria2.addTorrent", [b64, [], options]))
        if not gid:
            raise ProviderError("aria2 RPC не вернул GID задачи")
        try:
            self._poll_until_done(
                gid=gid,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                timeout_seconds=timeout_seconds,
                stall_timeout_seconds=stall_timeout_seconds,
                label="Торрент (aria2)",
                metadata_mode=False,
            )
        finally:
            try:
                self._call("aria2.removeDownloadResult", [gid], timeout=4.0)
            except Exception:
                pass

    def fetch_magnet_metadata(
        self,
        magnet_uri: str,
        meta_dir: Path,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
        timeout_seconds: int = 180,
        stall_timeout_seconds: int = 120,
    ) -> bytes:
        meta_dir.mkdir(parents=True, exist_ok=True)
        if progress_cb:
            progress_cb(2.0, "Получение метаданных торрента (aria2 RPC / DHT)...")
        options: dict[str, str] = {
            "dir": str(meta_dir),
            "bt-metadata-only": "true",
            "bt-save-metadata": "true",
            "seed-time": "0",
        }
        gid = str(self._call("aria2.addUri", [[magnet_uri], options]))
        if not gid:
            raise ProviderError("aria2 RPC не вернул GID для magnet-ссылки")
        try:
            self._poll_until_done(
                gid=gid,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                timeout_seconds=timeout_seconds,
                stall_timeout_seconds=stall_timeout_seconds,
                label="Magnet-метаданные (aria2)",
                metadata_mode=True,
            )
        finally:
            try:
                self._call("aria2.removeDownloadResult", [gid], timeout=4.0)
            except Exception:
                pass
        saved = sorted(meta_dir.glob("*.torrent"))
        if not saved:
            raise ProviderError("aria2 RPC завершил magnet-метаданные, но .torrent файл не сохранён")
        return saved[0].read_bytes()
