"""Base provider interface, data types, and common exception classes."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from app.config import BinaryResolver
from app.models import AppSettings, TaskRecord
from app.security import CredentialVault

ProgressCb = Optional[Callable[[float, str], None]]


class ProviderError(RuntimeError):
    """Non-auth error while resolving or downloading media."""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class ProviderAuthError(ProviderError):
    """Expired credentials, missing cookies, or CAPTCHA challenge requiring user login."""

    def __init__(self, message: str):
        super().__init__(message, retryable=False)


class ProviderNonVideoError(ProviderError):
    """Source contains only audio/non-video assets and should be skipped."""

    def __init__(self, message: str):
        super().__init__(message, retryable=False)


@dataclass
class ResolvedMediaItem:
    item_id: str
    title: str
    season: Optional[int] = None
    episode: Optional[int] = None
    download_url: str = ""
    ext: str = ".mp4"
    is_hls: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    cookies_netscape: str = ""
    local_path: Optional[Path] = None
    torrent_bytes: Optional[bytes] = None
    torrent_file_indices: list[int] = field(default_factory=list)
    is_dvd_vob_set: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


class DownloadProvider:
    name: str = "base"

    def __init__(self, settings: AppSettings, vault: CredentialVault, resolver: BinaryResolver):
        self.settings = settings
        self.vault = vault
        self.resolver = resolver

    async def resolve(self, task: TaskRecord) -> list[ResolvedMediaItem]:
        """Resolve a task into 1 movie item or multiple episode items."""
        raise NotImplementedError

    def download_item(
        self,
        item: ResolvedMediaItem,
        dest_dir: Path,
        progress_cb: ProgressCb = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        """Download a resolved media item (video + audio) into dest_dir and return final Path."""
        raise NotImplementedError
