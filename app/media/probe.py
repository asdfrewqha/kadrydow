"""FFprobe media inspection, audio stream selection, HDR detection, and filter capability probing."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Optional

from app.config import BinaryResolver

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
_FILTER_CACHE: dict[str, set[str]] = {}


@dataclass
class MediaInfo:
    path: Path
    duration_seconds: float
    width: int
    height: int
    fps: float
    video_codec: str
    pix_fmt: str
    color_space: str
    color_transfer: str
    color_primaries: str
    color_range: str
    is_hdr: bool
    has_color_metadata: bool
    sar: str = "1:1"
    dar: str = ""
    is_interlaced: bool = False
    audio_streams: list[dict[str, Any]] = field(default_factory=list)
    best_audio_index: Optional[int] = None
    best_audio_codec: str = ""
    best_audio_sample_rate: int = 0
    best_audio_channels: int = 0
    raw_video_stream: dict[str, Any] = field(default_factory=dict)
    raw_format: dict[str, Any] = field(default_factory=dict)
    decoded_color_samples: list[dict[str, Any]] = field(default_factory=list)


def get_available_filters(resolver: BinaryResolver) -> set[str]:
    ff = resolver.ffmpeg
    if not ff:
        return set()
    key = str(ff)
    if key in _FILTER_CACHE:
        return _FILTER_CACHE[key]
    try:
        proc = subprocess.run(
            [str(ff), "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=15,
            env=resolver.subprocess_env(),
        )
        filters: set[str] = set()
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and len(parts[0]) >= 3 and parts[1].isidentifier():
                filters.add(parts[1])
        _FILTER_CACHE[key] = filters
        return filters
    except Exception:
        return set()


def has_zscale_tonemap(resolver: BinaryResolver) -> bool:
    filters = get_available_filters(resolver)
    return "zscale" in filters and "tonemap" in filters


def build_hdr_to_sdr_vf(resolver: BinaryResolver) -> str:
    """Return an HDR->SDR BT.709 video filter chain supported by the resolved FFmpeg build."""
    if has_zscale_tonemap(resolver):
        return (
            "zscale=t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv"
        )
    # Fallback when libzimg (zscale) is not compiled into ffmpeg (e.g. bundled macOS builds)
    return "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,eq=gamma=1.35:saturation=0.85"


def _parse_fps(rate_str: str) -> float:
    try:
        frac = Fraction(rate_str or "0/1")
        return float(frac) if frac.denominator else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def select_best_audio_stream(audio_streams: list[dict[str, Any]]) -> Optional[int]:
    """Select the relative audio stream index (0:a:{idx}), preferring Russian."""
    if not audio_streams:
        return None
    for idx, st in enumerate(audio_streams):
        tags = st.get("tags") or {}
        lang = str(tags.get("language") or "").lower().strip()
        title = str(tags.get("title") or "").lower().strip()
        if lang in ("ru", "rus", "russian") or lang.startswith("ru-") or "русск" in title or "dub" in title:
            return idx
    return 0


def _detect_hdr(video_stream: dict[str, Any], decoded_samples: list[dict[str, Any]]) -> bool:
    trc = str(video_stream.get("color_transfer") or "").lower()
    prim = str(video_stream.get("color_primaries") or "").lower()
    if trc in HDR_TRANSFERS or prim == "bt2020":
        return True
    for sample in decoded_samples:
        if str(sample.get("color_transfer") or "").lower() in HDR_TRANSFERS:
            return True
        if str(sample.get("color_primaries") or "").lower() == "bt2020":
            return True
    side_text = json.dumps([video_stream.get("side_data_list", []), decoded_samples]).lower()
    return any(tok in side_text for tok in ("mastering display", "content light", "dovi", "dolby vision", "hdr10"))


def probe_media(path: Path, resolver: BinaryResolver, sample_color_frames: bool = True) -> MediaInfo:
    """Inspect a media file with ffprobe (video, audio tracks, duration, and HDR/color metadata)."""
    _, ffprobe = resolver.require_ffmpeg()
    env = resolver.subprocess_env()
    extra_probe = (
        ["-probesize", "50M", "-analyzeduration", "50M"]
        if Path(path).suffix.lower() in (".vob", ".mpg", ".mpeg", ".ts", ".m2ts")
        else []
    )
    proc = subprocess.run(
        [
            str(ffprobe),
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            *extra_probe,
            str(path),
        ],
        capture_output=True,
        timeout=120,
        env=env,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace")[-1200:]
        raise RuntimeError(f"ffprobe не смог прочитать файл {path.name}: {err}")

    data = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video_streams = [s for s in streams if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1]
    if not video_streams:
        raise ValueError(f"В файле {path.name} нет видеодорожки")
    v = video_streams[0]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    decoded_samples: list[dict[str, Any]] = []
    if sample_color_frames:
        try:
            dproc = subprocess.run(
                [
                    str(ffprobe),
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-read_intervals",
                    "%+#16",
                    "-show_frames",
                    "-show_entries",
                    "frame=width,height,sample_aspect_ratio,interlaced_frame,color_range,color_space,color_transfer,color_primaries,side_data_list",
                    "-of",
                    "json",
                    *extra_probe,
                    str(path),
                ],
                capture_output=True,
                timeout=60,
                env=env,
            )
            if dproc.returncode == 0 and dproc.stdout:
                decoded_samples = json.loads(dproc.stdout.decode("utf-8", errors="replace")).get("frames") or []
        except Exception:
            decoded_samples = []

    duration = 0.0
    for candidate in (fmt.get("duration"), v.get("duration")):
        try:
            val = float(candidate)
            if val > 0:
                duration = val
                break
        except (TypeError, ValueError):
            continue

    width = int(v.get("width") or 0)
    height = int(v.get("height") or 0)
    sar = str(v.get("sample_aspect_ratio") or "1:1").strip()
    dar = str(v.get("display_aspect_ratio") or "").strip()
    field_order = str(v.get("field_order") or "").lower().strip()
    is_interlaced = field_order in {"tt", "bb", "tb", "bt"}

    if sample_color_frames and duration > 30.0:
        try:
            mproc = subprocess.run(
                [
                    str(ffprobe),
                    "-v",
                    "error",
                    "-ss",
                    f"{duration * 0.25:.1f}",
                    "-select_streams",
                    "v:0",
                    "-read_intervals",
                    "%+#1",
                    "-show_frames",
                    "-show_entries",
                    "frame=pkt_size,width,height,sample_aspect_ratio,interlaced_frame,color_space,color_transfer,color_primaries",
                    "-of",
                    "json",
                    *extra_probe,
                    str(path),
                ],
                capture_output=True,
                timeout=30,
                env=env,
            )
            if mproc.returncode == 0 and mproc.stdout:
                mframes = json.loads(mproc.stdout.decode("utf-8", errors="replace")).get("frames") or []
                if mframes:
                    mf = mframes[0]
                    decoded_samples.append(mf)
                    msar = str(mf.get("sample_aspect_ratio") or "").strip()
                    if msar not in ("", "0:1", "1:1", "unknown", "N/A") and msar != sar:
                        sar = msar
                        if width > 0 and height > 0 and ":" in msar:
                            sn, sd = msar.split(":", 1)
                            if sn.isdigit() and sd.isdigit() and int(sd) > 0:
                                dar = f"{round((width * int(sn)) / (height * int(sd)) * 100)}:100"
                    if mf.get("interlaced_frame") == 1:
                        is_interlaced = True
        except Exception:
            pass

    if any(s.get("interlaced_frame") == 1 for s in decoded_samples):
        is_interlaced = True

    color_space = str(v.get("color_space") or "unknown")
    color_transfer = str(v.get("color_transfer") or "unknown")
    color_primaries = str(v.get("color_primaries") or "unknown")
    color_range = str(v.get("color_range") or "unknown")
    has_color_meta = all(
        x not in ("", "unknown", "unspecified")
        for x in (color_space, color_transfer, color_primaries)
    )
    is_hdr = _detect_hdr(v, decoded_samples)

    best_audio_idx = select_best_audio_stream(audio_streams)
    best_a_codec = ""
    best_a_sr = 0
    best_a_ch = 0
    if best_audio_idx is not None:
        a = audio_streams[best_audio_idx]
        best_a_codec = str(a.get("codec_name") or "")
        try:
            best_a_sr = int(a.get("sample_rate") or 0)
        except (TypeError, ValueError):
            best_a_sr = 0
        try:
            best_a_ch = int(a.get("channels") or 0)
        except (TypeError, ValueError):
            best_a_ch = 0

    return MediaInfo(
        path=Path(path),
        duration_seconds=duration,
        width=width,
        height=height,
        fps=_parse_fps(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1"),
        video_codec=str(v.get("codec_name") or ""),
        pix_fmt=str(v.get("pix_fmt") or ""),
        color_space=color_space,
        color_transfer=color_transfer,
        color_primaries=color_primaries,
        color_range=color_range,
        is_hdr=is_hdr,
        has_color_metadata=has_color_meta,
        sar=sar,
        dar=dar,
        is_interlaced=is_interlaced,
        audio_streams=audio_streams,
        best_audio_index=best_audio_idx,
        best_audio_codec=best_a_codec,
        best_audio_sample_rate=best_a_sr,
        best_audio_channels=best_a_ch,
        raw_video_stream=v,
        raw_format=fmt,
        decoded_color_samples=decoded_samples,
    )
