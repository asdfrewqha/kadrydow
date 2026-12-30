"""Pydantic schemas for KadroPipeline."""
from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field

ProviderName = Literal["kinopub", "rutracker", "kinogo", "generic", "local"]
TaskStage = Literal[
    "queued",
    "downloading",
    "downloaded",
    "transcoding",
    "transcoded",
    "extracting",
    "cleaning",
    "completed",
    "skipped",
    "failed",
    "paused",
]
RowClassification = Literal[
    "ready_verified",
    "ready_needs_check",
    "skipped_no_source",
    "skipped_non_video",
    "invalid",
]


class AppSettings(BaseModel):
    disk1_path: str = ""
    disk2_path: str = ""
    disk3_path: str = ""
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    aria2c_path: str = ""
    delete_source_after_processing: bool = True
    overwrite_existing: bool = False
    prefer_sdr: bool = True
    tonemap_hdr_to_sdr: bool = True
    assume_bt709_sdr: bool = True
    chunk_seconds: int = Field(default=300, ge=30, le=600)
    scene_threshold: float = Field(default=0.30, gt=0.05, lt=0.95)
    stills_max_width: int = Field(default=1920, ge=0, le=7680)
    stills_only_sharpest: bool = False
    stills_contact_sheets: bool = False
    video_crf: int = Field(default=28, ge=18, le=40)
    video_maxrate: str = "450k"
    video_bufsize: str = "900k"
    audio_bitrate: str = "64k"
    max_retries: int = Field(default=3, ge=0, le=10)
    parallel_downloads: int = Field(default=2, ge=1, le=8)
    download_timeout_seconds: int = Field(default=1800, ge=10, le=28800)
    stall_timeout_seconds: int = Field(default=180, ge=5, le=3600)
    processing_timeout_seconds: int = Field(default=2700, ge=10, le=28800)
    vpn_require_active: bool = False
    vpn_home_ip: str = ""
    vpn_blocked_countries: list[str] = Field(default_factory=list)
    include_needs_check: bool = True
    auto_expand_series: bool = True
    rutracker_base_url: str = "https://rutracker.org"
    kinopub_api_url: str = "https://api.service-kp.com"
    kinopub_device_title: str = "KadroPipeline"


class SettingsUpdate(BaseModel):
    disk1_path: Optional[str] = None
    disk2_path: Optional[str] = None
    disk3_path: Optional[str] = None
    ffmpeg_path: Optional[str] = None
    ffprobe_path: Optional[str] = None
    aria2c_path: Optional[str] = None
    delete_source_after_processing: Optional[bool] = None
    overwrite_existing: Optional[bool] = None
    prefer_sdr: Optional[bool] = None
    tonemap_hdr_to_sdr: Optional[bool] = None
    assume_bt709_sdr: Optional[bool] = None
    chunk_seconds: Optional[int] = Field(default=None, ge=30, le=600)
    scene_threshold: Optional[float] = Field(default=None, gt=0.05, lt=0.95)
    stills_max_width: Optional[int] = Field(default=None, ge=0, le=7680)
    stills_only_sharpest: Optional[bool] = None
    stills_contact_sheets: Optional[bool] = None
    video_crf: Optional[int] = Field(default=None, ge=18, le=40)
    video_maxrate: Optional[str] = None
    video_bufsize: Optional[str] = None
    audio_bitrate: Optional[str] = None
    max_retries: Optional[int] = Field(default=None, ge=0, le=10)
    parallel_downloads: Optional[int] = Field(default=None, ge=1, le=8)
    download_timeout_seconds: Optional[int] = Field(default=None, ge=10, le=28800)
    stall_timeout_seconds: Optional[int] = Field(default=None, ge=5, le=3600)
    processing_timeout_seconds: Optional[int] = Field(default=None, ge=10, le=28800)
    vpn_require_active: Optional[bool] = None
    vpn_home_ip: Optional[str] = None
    vpn_blocked_countries: Optional[list[str]] = None
    include_needs_check: Optional[bool] = None
    auto_expand_series: Optional[bool] = None
    rutracker_base_url: Optional[str] = None
    kinopub_api_url: Optional[str] = None
    kinopub_device_title: Optional[str] = None


class ParsedCsvRow(BaseModel):
    row_number: int
    certificate_number: str
    item_id: str
    title: str
    original_title: str = ""
    year: Optional[int] = None
    is_series: bool = False
    media_type: str = ""
    provider: ProviderName = "generic"
    source_url: str = ""
    source_id: str = ""
    status_raw: str = ""
    candidate_title: str = ""
    classification: RowClassification
    reason: str = ""
    already_completed: bool = False
    has_disk1_source: bool = False
    has_disk2_video: bool = False
    has_disk3_stills: bool = False
    raw_extra: dict[str, str] = Field(default_factory=dict)


class CsvPreviewResult(BaseModel):
    filename: str
    encoding: str
    delimiter: str
    total_rows: int
    detected_schema: str
    columns: list[str]
    counts: dict[str, int]
    sample_ready: list[ParsedCsvRow] = Field(default_factory=list)
    sample_skipped: list[ParsedCsvRow] = Field(default_factory=list)
    sample_non_video: list[ParsedCsvRow] = Field(default_factory=list)
    sample_invalid: list[ParsedCsvRow] = Field(default_factory=list)


class CsvImportRequest(BaseModel):
    workspace_file: Optional[str] = None
    include_needs_check: bool = True
    skip_already_completed: bool = True


class TaskRecord(BaseModel):
    id: int
    batch_id: Optional[int] = None
    item_id: str
    certificate_number: str
    title: str
    original_title: str = ""
    year: Optional[int] = None
    is_series: bool = False
    season: Optional[int] = None
    episode: Optional[int] = None
    provider: str
    source_url: str = ""
    source_id: str = ""
    status_raw: str = ""
    classification: str = "ready_verified"
    stage: TaskStage = "queued"
    download_progress: float = 0.0
    transcode_progress: float = 0.0
    stills_progress: float = 0.0
    message: str = ""
    error: str = ""
    retries: int = 0
    source_path: str = ""
    disk2_path: str = ""
    disk3_dir: str = ""
    source_deleted: bool = False
    was_hdr: bool = False
    has_audio: bool = True
    parent_task_id: Optional[int] = None
    episode_meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


class NetworkStatus(BaseModel):
    ip: str = ""
    country: str = ""
    country_code: str = ""
    isp: str = ""
    tunnel_interfaces: list[str] = Field(default_factory=list)
    vpn_likely_active: bool = False
    vpn_ok: bool = True
    reason: str = ""
    error: str = ""


class CredentialSaveRequest(BaseModel):
    username: str = ""
    password: str = ""
    api_token: str = ""
    refresh_token: str = ""
    cookies_raw: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class BrowserCookieImportRequest(BaseModel):
    browser: Literal["chrome", "edge", "firefox", "safari", "brave", "opera", "chromium"]
    domain_filter: str = ""


class MkdirRequest(BaseModel):
    path: str
    name: str


class DirectLoginBody(BaseModel):
    username: str = ""
    password: str = ""
    login_url: str = ""


class BrowserLoginBody(BaseModel):
    login_url: str = ""
    custom_domain: str = ""


class BulkTaskActionRequest(BaseModel):
    task_ids: list[int] = Field(default_factory=list, min_length=1, max_length=2000)
    action: Literal["retry", "skip", "delete"]
