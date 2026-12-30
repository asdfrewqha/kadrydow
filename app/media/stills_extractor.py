"""Disk 1 -> Disk 3 stills extractor outputting a clean flat folder of ready-to-use .webp stills.

Stages resumable 5-minute chunks inside a hidden `.work/` directory during extraction, then
atomically flattens all frames directly into `{disk3}/{item_id}/p0001w01c1.webp` with continuous
global plan numbering across the entire film, unified `catalog.json` + `editorial.csv`, and zero
temporary `chunk-*` subfolders or FFmpeg log spam.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import shutil
import struct
import subprocess
import threading
import time
from bisect import bisect_left
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
from PIL import Image, ImageCms, ImageDraw, ImageFont

from app.config import BinaryResolver
from app.media.disk_state import is_legacy_chunked_disk3
from app.media.probe import HDR_TRANSFERS, build_hdr_to_sdr_vf

SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
ProgressCb = Optional[Callable[[float, str], None]]
_PLAN_ID_RE = re.compile(r"^p(\d+)(w\d+c\d+)$")
_CHUNK_DIR_RE = re.compile(r"^chunk-\d+$")
_SLICE_BYTES = 2 * 1024 * 1024  # 2 MiB slice for fast file fingerprinting


def write_json(path: Path, data: Any) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def compute_fast_media_fingerprint(path: Path) -> str:
    """Compute a fast SHA-256 fingerprint from file size + 3x2 MiB slices (<10 ms even on 30 GB files)."""
    size = path.stat().st_size
    digest = hashlib.sha256()
    digest.update(struct.pack(">Q", size))
    with path.open("rb") as handle:
        if size <= _SLICE_BYTES * 3:
            for block in iter(lambda: handle.read(_SLICE_BYTES), b""):
                digest.update(block)
        else:
            offsets = (0, max(0, (size // 2) - (_SLICE_BYTES // 2)), max(0, size - _SLICE_BYTES))
            for off in offsets:
                handle.seek(off)
                digest.update(handle.read(_SLICE_BYTES))
    return digest.hexdigest()


def _run_cmd(args: list[str], env: dict[str, str], timeout: int = 1800) -> subprocess.CompletedProcess:
    result = subprocess.run(args, capture_output=True, timeout=timeout, env=env)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace")[-2500:])
    return result


def probe_for_stills(path: Path, resolver: BinaryResolver) -> dict[str, Any]:
    """Probe video stream, timeline, and color metadata quickly (no full-movie packet dump unless needed)."""
    _, ffprobe = resolver.require_ffmpeg()
    env = resolver.subprocess_env()
    extra_probe = (
        ["-probesize", "50M", "-analyzeduration", "50M"]
        if Path(path).suffix.lower() in (".vob", ".mpg", ".mpeg", ".ts", ".m2ts")
        else []
    )

    # Fast header + first 12 packets probe
    result = _run_cmd(
        [
            str(ffprobe),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_streams",
            "-show_format",
            "-read_intervals",
            "%+#12",
            "-show_packets",
            "-show_entries",
            "packet=pts,dts,duration",
            "-of",
            "json",
            *extra_probe,
            str(path),
        ],
        env=env,
    )
    data = json.loads(result.stdout.decode("utf-8", errors="replace"))
    if not data.get("streams"):
        raise ValueError("No video stream")
    stream = data["streams"][0]

    # Sample up to 32 decoded frames to catch untagged HDR
    try:
        decoded = _run_cmd(
            [
                str(ffprobe),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-read_intervals",
                "%+#32",
                "-show_frames",
                "-show_entries",
                "frame=width,height,sample_aspect_ratio,interlaced_frame,color_range,color_space,color_transfer,color_primaries,side_data_list",
                "-of",
                "json",
                *extra_probe,
                str(path),
            ],
            env=env,
            timeout=120,
        )
        stream["decoded_color_samples"] = json.loads(decoded.stdout.decode("utf-8", errors="replace")).get("frames", [])
    except Exception:
        stream["decoded_color_samples"] = []

    tb = Fraction(stream.get("time_base") or "1/1000")
    rate_str = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "0/1"
    try:
        rate = Fraction(rate_str)
    except (ValueError, ZeroDivisionError):
        rate = Fraction(0)
    fallback = Fraction(1, 1) / rate if rate else Fraction(0)

    def _parse_packets(raw_pkts: list[dict[str, Any]]) -> tuple[list[tuple[int, int]], bool]:
        out: list[tuple[int, int]] = []
        used_dts = False
        for p in raw_pkts:
            ts = p.get("pts")
            if ts is None:
                ts = p.get("dts")
                if ts is not None:
                    used_dts = True
            if ts is not None:
                out.append((int(ts), int(p.get("duration") or 0)))
        out.sort(key=lambda item: item[0])
        return out, used_dts

    packets, used_dts_fallback = _parse_packets(data.pop("packets", []))
    fmt_duration = 0.0
    for cand in ((data.get("format") or {}).get("duration"), stream.get("duration")):
        try:
            val = float(cand or 0.0)
            if val > 0:
                fmt_duration = val
                break
        except (TypeError, ValueError):
            continue

    first_pts_val = packets[0][0] if packets else int(stream.get("start_pts") or 0)
    if fmt_duration > 0:
        timeline: dict[str, Any] = {
            "first_pts": first_pts_val,
            "time_base": str(tb),
            "first_pts_seconds": float(first_pts_val * tb),
            "duration_seconds": fmt_duration,
            "packet_count": int(stream.get("nb_frames") or 0) or len(packets),
        }
        if used_dts_fallback:
            timeline["used_dts_fallback"] = True
    else:
        # Rare fallback: header/stream lacks duration, so scan all packets once
        full_res = _run_cmd(
            [
                str(ffprobe),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_packets",
                "-show_entries",
                "packet=pts,dts,duration",
                "-of",
                "json",
                *extra_probe,
                str(path),
            ],
            env=env,
        )
        full_pkts, used_dts_fallback = _parse_packets(
            json.loads(full_res.stdout.decode("utf-8", errors="replace")).get("packets", [])
        )
        if not full_pkts:
            raise ValueError("No video timestamps or duration")
        first = full_pkts[0][0] * tb
        end = max(pts * tb + (duration * tb if duration else fallback) for pts, duration in full_pkts)
        duration_sec = float(end - first)
        if duration_sec <= 0:
            raise ValueError("No valid video duration")
        timeline = {
            "first_pts": full_pkts[0][0],
            "time_base": str(tb),
            "first_pts_seconds": float(first),
            "duration_seconds": duration_sec,
            "packet_count": len(full_pkts),
        }
        if used_dts_fallback:
            timeline["used_dts_fallback"] = True

    # Sample one mid-film frame for long videos to catch mid-stream SAR/DAR changes (e.g. 4:3 bars -> 16:9 DVD)
    effective_sar = str(stream.get("sample_aspect_ratio") or "1:1").strip()
    if timeline["duration_seconds"] > 30.0:
        try:
            mid = _run_cmd(
                [
                    str(ffprobe),
                    "-v",
                    "error",
                    "-ss",
                    f"{timeline['duration_seconds'] * 0.25:.1f}",
                    "-select_streams",
                    "v:0",
                    "-read_intervals",
                    "%+#1",
                    "-show_frames",
                    "-show_entries",
                    "frame=width,height,sample_aspect_ratio,interlaced_frame,color_range,color_space,color_transfer,color_primaries",
                    "-of",
                    "json",
                    *extra_probe,
                    str(path),
                ],
                env=env,
                timeout=30,
            )
            mframes = json.loads(mid.stdout.decode("utf-8", errors="replace")).get("frames", [])
            if mframes:
                stream["decoded_color_samples"].extend(mframes)
                msar = str(mframes[0].get("sample_aspect_ratio") or "").strip()
                if msar not in ("", "0:1", "1:1", "unknown", "N/A"):
                    effective_sar = msar
        except Exception:
            pass

    stream["effective_sar"] = effective_sar
    stream["effective_interlaced"] = bool(
        str(stream.get("field_order") or "").lower().strip() in {"tt", "bb", "tb", "bt"}
        or any(s.get("interlaced_frame") == 1 for s in stream.get("decoded_color_samples") or [])
    )

    data["timeline"] = timeline
    return data


def _build_stills_geometry_filters(stream: dict[str, Any], max_width: int) -> tuple[str, str]:
    """Return (pre_select_vf, post_color_scale_vf) for deinterlacing and square-pixel SAR unsqueezing."""
    pre_vf = "yadif=mode=send_frame:parity=auto:deint=interlaced," if stream.get("effective_interlaced") else ""
    sar_str = str(stream.get("effective_sar") or stream.get("sample_aspect_ratio") or "1:1").strip()
    num, den = 1, 1
    if ":" in sar_str:
        parts = sar_str.split(":", 1)
        if parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) > 0 and int(parts[1]) > 0:
            num, den = int(parts[0]), int(parts[1])
    w = int(stream.get("width") or 0)
    h = int(stream.get("height") or 0)
    if w > 0 and h > 0:
        sq_w = max(2, int(round(w * (num / den) / 2.0)) * 2)
        sq_h = max(2, int(round(h / 2.0)) * 2)
        if max_width and sq_w > max_width:
            final_w = max(2, (max_width // 2) * 2)
            final_h = max(2, int(round(sq_h * (final_w / sq_w) / 2.0)) * 2)
        else:
            final_w, final_h = sq_w, sq_h
        if (final_w, final_h) != (w, h) or num != den:
            return pre_vf, f",scale={final_w}:{final_h}:flags=bicubic,setsar=1"
        return pre_vf, ""
    return pre_vf, (f",scale=w='min(iw,{max_width})':h=-2" if max_width else "")


def resilient_color_policy(
    stream: dict[str, Any],
    resolver: BinaryResolver,
    assume_bt709: bool = True,
    tonemap_hdr: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Build FFmpeg color conversion filter; auto-tonemap HDR->SDR and assume BT.709 when untagged."""
    properties = {
        k: stream.get(k)
        for k in ("color_space", "color_transfer", "color_primaries", "color_range")
    }
    samples = stream.get("decoded_color_samples") or []
    side = json.dumps([stream.get("side_data_list", []), samples]).lower()

    is_hdr = (
        properties["color_transfer"] in HDR_TRANSFERS
        or properties["color_primaries"] == "bt2020"
        or any(s.get("color_transfer") in HDR_TRANSFERS for s in samples)
        or any(s.get("color_primaries") == "bt2020" for s in samples)
        or any(x in side for x in ("mastering display", "content light", "dovi", "dolby vision", "hdr10"))
    )

    if is_hdr and tonemap_hdr:
        vf = build_hdr_to_sdr_vf(resolver) + ",scale=in_range=tv:out_range=pc,format=rgb24"
        return vf, {
            "source_properties": properties,
            "interpretation": "hdr_tonemapped_to_bt709_sdr",
            "color_verified": False,
            "manual_review_required": True,
            "output": "8-bit sRGB preview with embedded ICC (tone-mapped from HDR)",
            "note": "HDR source automatically tone-mapped to BT.709 SDR.",
        }

    for key in list(properties.keys()):
        values = {s[key] for s in samples if s.get(key) not in (None, "unknown", "unspecified")}
        if properties[key] not in (None, "unknown", "unspecified"):
            values.add(properties[key])
        if values:
            properties[key] = sorted(values)[0]

    known = (
        all(properties[k] == "bt709" for k in ("color_space", "color_transfer", "color_primaries"))
        and properties["color_range"] in {"tv", "pc"}
    )
    if not known and not assume_bt709:
        raise ValueError("Color metadata is missing and assume_bt709 is disabled")

    input_range = properties["color_range"] if properties["color_range"] in {"tv", "pc"} else "tv"
    non_bt709 = any(
        properties[k] not in (None, "unknown", "unspecified", "bt709")
        for k in ("color_space", "color_transfer", "color_primaries")
    )
    if non_bt709:
        vf = f"scale=in_range={input_range}:out_range=pc,format=rgb24"
        interpretation = "legacy_sdr_to_srgb_assumption"
    elif (
        not known
        and all(properties[k] in (None, "unknown", "unspecified") for k in ("color_space", "color_transfer", "color_primaries"))
        and 0 < int(stream.get("height") or 0) <= 576
    ):
        vf = f"scale=in_color_matrix=bt601:in_range={input_range}:out_range=pc,format=rgb24"
        interpretation = "bt601_sd_to_srgb_assumption"
    else:
        vf = (
            f"colorspace=iall=bt709:irange={input_range}:all=bt709:trc=srgb:range=pc:format=yuv444p12,"
            "scale=in_range=pc:out_range=pc,format=rgb24"
        )
        interpretation = "bt709_sdr_from_metadata" if known else "bt709_sdr_assumption"

    return vf, {
        "source_properties": properties,
        "interpretation": interpretation,
        "color_verified": False,
        "manual_review_required": True,
        "output": "8-bit sRGB preview with embedded ICC",
        "note": "Encoded source is preserved.",
    }


def _timestamps(stderr: bytes) -> tuple[list[int], Optional[Fraction]]:
    text = stderr.decode(errors="replace")
    bases = re.findall(r"config in time_base:\s*(\d+/\d+)", text)
    pts = [int(v) for v in re.findall(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:", text)]
    if pts and not bases:
        return pts, Fraction(1, 1000)
    return pts, Fraction(bases[0]) if bases else None


def _remaining_timeout(deadline: Optional[float], cap: int = 1800) -> int:
    if deadline is None:
        return cap
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("Превышен таймаут нарезки стиллов")
    return max(1, min(cap, int(rem)))


def _detect_cuts(
    path: Path,
    start: float,
    duration: float,
    threshold: float,
    origin: float,
    resolver: BinaryResolver,
    deadline: Optional[float] = None,
) -> list[float]:
    ffmpeg, _ = resolver.require_ffmpeg()
    env = resolver.subprocess_env()
    try:
        result = _run_cmd(
            [
                str(ffmpeg),
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "info",
                "-copyts",
                "-ss",
                str(start),
                "-t",
                str(duration),
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                f"scale=320:-2,select='gt(scene,{threshold})',showinfo",
                "-fps_mode",
                "vfr",
                "-f",
                "null",
                "-",
            ],
            env=env,
            timeout=_remaining_timeout(deadline, 1800),
        )
        pts, tb = _timestamps(result.stderr)
        if not pts or tb is None:
            return []
        return sorted(
            set(
                float(p * tb) - origin
                for p in pts
                if start + 0.001 < float(p * tb) - origin < start + duration - 0.001
            )
        )
    except Exception:
        return []


def _extract_single_frame(
    path: Path,
    position: float,
    vf: str,
    max_width: int,
    origin: float,
    resolver: BinaryResolver,
    pre_vf: str = "",
    post_scale: Optional[str] = None,
    deadline: Optional[float] = None,
) -> tuple[Image.Image, int, Fraction]:
    """Extract one frame with exact -copyts/select fallback + broken-DTS fallback."""
    ffmpeg, _ = resolver.require_ffmpeg()
    env = resolver.subprocess_env()
    scale = post_scale if post_scale is not None else (f",scale=w='min(iw,{max_width})':h=-2" if max_width else "")

    # Attempt 1: fast seek with -copyts (0.1s accuracy)
    try:
        res = _run_cmd(
            [
                str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "info",
                "-copyts", "-ss", f"{max(0.0, position):.6f}", "-i", str(path),
                "-map", "0:v:0", "-an", "-sn", "-dn",
                "-vf", f"{pre_vf}showinfo," + vf + scale,
                "-frames:v", "1", "-fps_mode", "passthrough",
                "-f", "image2pipe", "-c:v", "png", "-",
            ],
            env=env,
            timeout=_remaining_timeout(deadline, 120),
        )
        pts, tb = _timestamps(res.stderr)
        if res.stdout and pts and tb is not None and abs(float(pts[0] * tb) - (origin + position)) <= 0.1:
            return Image.open(io.BytesIO(res.stdout)).convert("RGB"), pts[0], tb
    except TimeoutError:
        raise
    except Exception:
        pass

    # Attempt 2: exact PTS select fallback with -copyts
    try:
        res = _run_cmd(
            [
                str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "info",
                "-copyts", "-i", str(path),
                "-map", "0:v:0", "-an", "-sn", "-dn",
                "-vf", f"{pre_vf}select='gte(t,{origin + max(0.0, position):.6f})',showinfo," + vf + scale,
                "-frames:v", "1", "-fps_mode", "passthrough",
                "-f", "image2pipe", "-c:v", "png", "-",
            ],
            env=env,
            timeout=_remaining_timeout(deadline, 180),
        )
        pts, tb = _timestamps(res.stderr)
        if res.stdout and pts and tb is not None:
            return Image.open(io.BytesIO(res.stdout)).convert("RGB"), pts[0], tb
    except TimeoutError:
        raise
    except Exception:
        pass

    # Attempt 3: relative seek fallback for DTS-only / broken timestamp containers
    try:
        res = _run_cmd(
            [
                str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "info",
                "-ss", f"{max(0.0, position):.6f}", "-i", str(path),
                "-map", "0:v:0", "-an", "-sn", "-dn",
                "-vf", f"{pre_vf}showinfo," + vf + scale,
                "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-",
            ],
            env=env,
            timeout=_remaining_timeout(deadline, 120),
        )
        if res.stdout:
            pts, tb = _timestamps(res.stderr)
            if pts and tb is not None:
                return Image.open(io.BytesIO(res.stdout)).convert("RGB"), pts[0], tb
            return Image.open(io.BytesIO(res.stdout)).convert("RGB"), int(round(position * 1000)), Fraction(1, 1000)
    except TimeoutError:
        raise
    except Exception:
        pass

    # Attempt 4: plain RGB24 fallback
    res = _run_cmd(
        [
            str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "info",
            "-ss", f"{max(0.0, position):.6f}", "-i", str(path),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"{pre_vf}format=rgb24" + scale,
            "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-",
        ],
        env=env,
        timeout=_remaining_timeout(deadline, 120),
    )
    if not res.stdout:
        raise ValueError(f"No frame decoded at position {position:.3f}s")
    return Image.open(io.BytesIO(res.stdout)).convert("RGB"), int(round(position * 1000)), Fraction(1, 1000)


def _batch_frames(
    path: Path,
    positions: list[float],
    vf: str,
    max_width: int,
    origin: float,
    output: Path,
    resolver: BinaryResolver,
    pre_vf: str = "",
    post_scale: Optional[str] = None,
    deadline: Optional[float] = None,
) -> dict[float, tuple[Path, int, Fraction]]:
    """Decode contiguous interval once inside temporary _batch/; returns position -> (png_path, pts, tb)."""
    ffmpeg, _ = resolver.require_ffmpeg()
    env = resolver.subprocess_env()
    folder = output / "_batch"
    folder.mkdir(exist_ok=True)
    targets = sorted(set(positions))
    terms = []
    for position in targets:
        target = origin + position - 1e-7
        terms.append(f"gte(t,{target:.9f})*if(isnan(prev_pts),1,lt(prev_pts*TB,{target:.9f}))")

    def balanced_sum(items: list[str]) -> str:
        if len(items) == 1:
            return items[0]
        middle = len(items) // 2
        return "(" + balanced_sum(items[:middle]) + "+" + balanced_sum(items[middle:]) + ")"

    expression = "gt(" + balanced_sum(terms) + ",0)"
    scale = post_scale if post_scale is not None else (f",scale=w='min(iw,{max_width})':h=-2" if max_width else "")
    start = max(0.0, targets[0] - 2.0)
    span = targets[-1] - start + 2.0

    result = _run_cmd(
        [
            str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "info",
            "-copyts", "-ss", str(start), "-t", str(span), "-i", str(path),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"{pre_vf}select='{expression}',showinfo," + vf + scale,
            "-fps_mode", "passthrough", "-c:v", "png", str(folder / "%06d.png"),
        ],
        env=env,
        timeout=_remaining_timeout(deadline, 1800),
    )
    pts, tb = _timestamps(result.stderr)
    images = sorted(p for p in folder.glob("*.png") if not p.name.startswith("."))
    if not images or tb is None or len(images) != len(pts):
        raise ValueError(f"Batch image/PTS mismatch: {len(images)} images / {len(pts)} PTS")
    actual = [float(p * tb) - origin for p in pts]
    mapping: dict[float, tuple[Path, int, Fraction]] = {}
    for position in targets:
        i = bisect_left(actual, position - 1e-7)
        if i == len(actual) or actual[i] - position > 0.1:
            raise ValueError(f"Batch extraction missed target {position}")
        mapping[position] = (images[i], pts[i], tb)
    return mapping


def _analyze_frame(image: Image.Image) -> dict[str, Any]:
    small = image.copy()
    small.thumbnail((320, 320))
    grey = np.asarray(small.convert("L"), dtype=np.float32)
    h, w = grey.shape

    def border(mask: np.ndarray) -> int:
        cap = max(1, int(len(mask) * 0.2))
        count = 0
        for value in mask[:cap]:
            if not value:
                break
            count += 1
        return 0 if count == cap else count

    rows = np.mean(grey <= 8, axis=1) >= 0.98
    cols = np.mean(grey <= 8, axis=0) >= 0.98
    top, bottom, left, right = border(rows), border(rows[::-1]), border(cols), border(cols[::-1])
    crop = small.crop((left, top, w - right, h - bottom))
    a = np.asarray(crop.convert("L"), dtype=np.float32)
    lap = a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:] - 4 * a[1:-1, 1:-1]
    sharp = float(lap.var()) if lap.size else 0.0
    lum = float(a.mean() / 255)
    ar = np.asarray(crop, dtype=np.float32)
    hash_pixels = np.asarray(crop.convert("L").resize((9, 8), Image.Resampling.LANCZOS))
    bits = hash_pixels[:, 1:] > hash_pixels[:, :-1]
    dhash = sum(int(bit) << i for i, bit in enumerate(bits.flatten()))
    q = crop.quantize(colors=5, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette() or []
    palette = [
        {"hex": "#%02x%02x%02x" % tuple(pal[i * 3 : i * 3 + 3]), "fraction": round(count / (crop.width * crop.height), 4)}
        for count, i in sorted(q.getcolors() or [], reverse=True)
    ]
    return {
        "sharpness_laplacian": sharp,
        "luminance": lum,
        "mean_rgb": ar.mean(axis=(0, 1)).tolist(),
        "dhash": f"{dhash:016x}",
        "palette": palette,
        "analysis_crop_hypothesis": {"left": left / w, "top": top / h, "right": right / w, "bottom": bottom / h},
        "flags": (["low_luminance"] if lum < 0.12 else []) + (["low_detail"] if sharp < 20 else []),
    }


def _timecode(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    secs, ms = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def _contact_sheet(output: Path, records: list[dict[str, Any]], assumption: bool) -> list[str]:
    selected = [r for r in records if r.get("selected_by_sharpness")]
    fonts = [
        "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    font = next((ImageFont.truetype(p, 16) for p in fonts if Path(p).exists()), ImageFont.load_default())
    pages: list[str] = []
    for offset in range(0, len(selected), 24):
        group = selected[offset : offset + 24]
        sheet = Image.new("RGB", (1280, 70 + math.ceil(len(group) / 4) * 220), "#15171b")
        draw = ImageDraw.Draw(sheet)
        draw.text((14, 10), "Кадры-кандидаты - редакторский отбор не выполнен", font=font, fill="white")
        draw.text(
            (14, 35),
            "Цвет: предположение BT.709 SDR; требует проверки"
            if assumption
            else "Цветовой тракт: BT.709 -> sRGB; требуется визуальная проверка",
            font=font,
            fill="#e7c56d",
        )
        for i, item in enumerate(group):
            x, y = (i % 4) * 320, (i // 4) * 220 + 70
            img_path = output / item["image"]
            if not img_path.is_file():
                continue
            with Image.open(img_path) as im:
                im.thumbnail((312, 176), Image.Resampling.LANCZOS)
                sheet.paste(im, (x + (320 - im.width) // 2, y + (176 - im.height) // 2))
            draw.text((x + 7, y + 182), item["timecode"] + "  " + item["id"], font=font, fill="white")
        name = f"contact-sheet-{len(pages) + 1:02d}.jpg"
        sheet.save(output / name, quality=92, icc_profile=SRGB)
        pages.append(name)
    return pages


def _write_editorial_csv(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "image", "timecode", "source_pts", "time_base", "selected", "status", "description_ru", "tags_ru", "flags"])
        for r in records:
            writer.writerow(
                [
                    r["id"],
                    r["image"],
                    r["timecode"],
                    r["source_pts"],
                    r["source_time_base"],
                    r["selected_by_sharpness"],
                    "pending",
                    "",
                    "",
                    ",".join((r.get("analysis") or {}).get("flags") or []),
                ]
            )


def _extract_chunk(
    path: Path,
    output: Path,
    resolver: BinaryResolver,
    start: float,
    duration: float,
    threshold: float,
    max_width: int,
    assume_bt709: bool,
    tonemap_hdr: bool,
    max_window: float,
    verified_metadata: dict[str, Any],
    verified_digest: str,
    cancel_event: Optional[threading.Event] = None,
    only_sharpest: bool = False,
    deadline: Optional[float] = None,
) -> dict[str, Any]:
    metadata = verified_metadata
    stream = metadata["streams"][0]
    vf, color = resilient_color_policy(stream, resolver, assume_bt709, tonemap_hdr)
    pre_vf, post_scale = _build_stills_geometry_filters(stream, max_width)
    origin = float(metadata["timeline"]["first_pts_seconds"])
    boundaries = [start] + _detect_cuts(path, start, duration, threshold, origin, resolver, deadline=deadline) + [start + duration]

    output.mkdir(parents=True, exist_ok=False)
    (output / "frames").mkdir()

    positions: list[float] = []
    for a, b in zip(boundaries, boundaries[1:]):
        windows = max(1, math.ceil((b - a) / max_window))
        for window in range(windows):
            lo = a + (b - a) * window / windows
            hi = a + (b - a) * (window + 1) / windows
            positions.extend(lo + (hi - lo) * fraction for fraction in (0.25, 0.5, 0.75))

    batch_map: Optional[dict[float, tuple[Path, int, Fraction]]] = None
    try:
        batch_map = _batch_frames(
            path, positions, vf, max_width, origin, output, resolver, pre_vf=pre_vf, post_scale=post_scale, deadline=deadline
        )
    except TimeoutError:
        shutil.rmtree(output / "_batch", ignore_errors=True)
        raise
    except Exception:
        shutil.rmtree(output / "_batch", ignore_errors=True)
        batch_map = None

    records: list[dict[str, Any]] = []
    for plan, (a, b) in enumerate(zip(boundaries, boundaries[1:]), 1):
        windows = max(1, math.ceil((b - a) / max_window))
        for window in range(windows):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Извлечение стиллов остановлено пользователем")
            lo = a + (b - a) * window / windows
            hi = a + (b - a) * (window + 1) / windows
            group: list[dict[str, Any]] = []
            seen: set[int] = set()
            for candidate, fraction in enumerate((0.25, 0.5, 0.75), 1):
                requested = lo + (hi - lo) * fraction
                if batch_map is not None and requested in batch_map:
                    file, pts, tb = batch_map[requested]
                    with Image.open(file) as src_im:
                        im = src_im.convert("RGB")
                    actual = float(pts * tb) - origin
                else:
                    try:
                        im, pts, tb = _extract_single_frame(
                            path,
                            requested,
                            vf,
                            max_width,
                            origin,
                            resolver,
                            pre_vf=pre_vf,
                            post_scale=post_scale,
                            deadline=deadline,
                        )
                    except TimeoutError:
                        raise
                    except Exception:
                        continue
                    decoded_sec = float(pts * tb) - origin
                    actual = decoded_sec if (lo - 1.0 <= decoded_sec <= hi + 1.0) else max(lo, min(hi, requested))
                if pts in seen or actual >= hi + 1e-6:
                    continue
                seen.add(pts)
                ident = f"p{plan:04d}w{window + 1:02d}c{candidate}"
                name = "frames/" + ident + ".webp"
                im.save(output / name, format="WEBP", lossless=True, method=0, icc_profile=SRGB)
                stats = _analyze_frame(im)
                similar = []
                for prev in records:
                    distance = bin(int(stats["dhash"], 16) ^ int(prev["analysis"]["dhash"], 16)).count("1")
                    delta = max(abs(x - y) for x, y in zip(stats["mean_rgb"], prev["analysis"]["mean_rgb"]))
                    if distance <= 4 and delta < 12:
                        similar.append(prev["id"])
                item = {
                    "id": ident,
                    "image": name,
                    "width": im.width,
                    "height": im.height,
                    "requested_seconds": requested,
                    "actual_seconds": actual,
                    "source_pts": pts,
                    "source_time_base": str(tb),
                    "source_pts_seconds": float(pts * tb),
                    "timecode": _timecode(actual),
                    "plan_start": a,
                    "plan_end": b,
                    "sampling_window_start": lo,
                    "sampling_window_end": hi,
                    "analysis": stats,
                    "possible_duplicates": similar,
                    "selected_by_sharpness": False,
                    "editorial_status": "pending",
                    "operator_tags": {},
                    "description_ru": None,
                }
                records.append(item)
                group.append(item)
            if group:
                best = max(group, key=lambda r: r["analysis"]["sharpness_laplacian"])
                best["selected_by_sharpness"] = True
                if only_sharpest:
                    for item in group:
                        if item is not best:
                            (output / item["image"]).unlink(missing_ok=True)
                            if item in records:
                                records.remove(item)

    if not records:
        raise RuntimeError("Не удалось извлечь ни одного кадра из фрагмента")

    if (output / "_batch").exists():
        shutil.rmtree(output / "_batch", ignore_errors=True)

    result = {
        "source_path": str(path),
        "source_sha256": verified_digest,
        "source_metadata": metadata,
        "color_pipeline": color,
        "parameters": {
            "start": start,
            "duration": duration,
            "scene_threshold": threshold,
            "max_width": max_width,
            "max_sampling_window_seconds": max_window,
        },
        "detected_plan_boundaries_seconds": boundaries,
        "frames": records,
    }
    write_json(output / "catalog.json", result)
    return result


def _merge_chunks_flat(
    chunks_parent: Path,
    output_dir: Path,
    generate_contact_sheets: bool = False,
) -> dict[str, Any]:
    """Flatten `chunk-XXX/frames/*.webp` from chunks_parent directly into output_dir with global plan IDs."""
    chunk_dirs = sorted(
        (p for p in chunks_parent.iterdir() if p.is_dir() and _CHUNK_DIR_RE.match(p.name) and (p / "catalog.json").is_file()),
        key=lambda p: p.name,
    )
    if not chunk_dirs:
        raise RuntimeError(f"В папке {chunks_parent} не найдены завершённые чанки с catalog.json")

    loaded_chunks: list[tuple[Path, dict[str, Any]]] = []
    expected_total = 0
    for cdir in chunk_dirs:
        cat = json.loads((cdir / "catalog.json").read_text(encoding="utf-8"))
        frames = cat.get("frames") or []
        for f in frames:
            src = cdir / str(f.get("image") or "")
            if not src.is_file():
                raise RuntimeError(f"Отсутствует кадр при сборке плоской папки: {src}")
        expected_total += len(frames)
        loaded_chunks.append((cdir, cat))

    if expected_total == 0:
        raise RuntimeError("В чанках нет ни одного кадра для объединения")

    output_dir.mkdir(parents=True, exist_ok=True)
    global_plan = 0
    all_records: list[dict[str, Any]] = []
    all_boundaries: list[float] = []
    moved_paths: list[Path] = []
    first_cat = loaded_chunks[0][1]

    for cdir, cat in loaded_chunks:
        chunk_plan_map: dict[str, int] = {}
        chunk_id_map: dict[str, str] = {}
        frames = cat.get("frames") or []

        # Pass 1: assign continuous global plan IDs preserving frame groupings
        for f in frames:
            old_id = str(f.get("id") or "")
            m = _PLAN_ID_RE.match(old_id)
            if m:
                local_plan = m.group(1)
                suffix = m.group(2)
                if local_plan not in chunk_plan_map:
                    global_plan += 1
                    chunk_plan_map[local_plan] = global_plan
                new_id = f"p{chunk_plan_map[local_plan]:04d}{suffix}"
            else:
                global_plan += 1
                new_id = f"p{global_plan:04d}w01c1"
            chunk_id_map[old_id] = new_id

        # Pass 2: move .webp files directly into output_dir
        for f in frames:
            old_id = str(f.get("id") or "")
            new_id = chunk_id_map[old_id]
            new_image = f"{new_id}.webp"
            src = cdir / str(f.get("image") or "")
            dst = output_dir / new_image
            if dst.exists() and src.resolve() != dst.resolve():
                # Extremely unlikely collision safeguard
                global_plan += 1
                new_id = f"p{global_plan:04d}w01c1"
                new_image = f"{new_id}.webp"
                dst = output_dir / new_image
            if src.resolve() != dst.resolve():
                shutil.move(str(src), str(dst))
            moved_paths.append(dst)

            rec = dict(f)
            rec["id"] = new_id
            rec["image"] = new_image
            rec["chunk_id"] = cdir.name
            rec["possible_duplicates"] = [chunk_id_map.get(str(d), str(d)) for d in (f.get("possible_duplicates") or [])]
            all_records.append(rec)

        for b in cat.get("detected_plan_boundaries_seconds") or []:
            if not all_boundaries or abs(float(b) - all_boundaries[-1]) > 1e-4:
                all_boundaries.append(float(b))

    if len(moved_paths) != expected_total or not all(p.is_file() for p in moved_paths):
        raise RuntimeError(f"Ошибка проверки переноса кадров: {len(moved_paths)} / {expected_total}")

    color_info = first_cat.get("color_pipeline") or {}
    pages: list[str] = []
    if generate_contact_sheets:
        assumption = color_info.get("interpretation") in (
            "bt709_sdr_assumption",
            "legacy_sdr_to_srgb_assumption",
            "bt601_sd_to_srgb_assumption",
        )
        pages = _contact_sheet(output_dir, all_records, assumption)

    unified = {
        "status": "completed",
        "layout": "flat",
        "source_path": first_cat.get("source_path", ""),
        "source_sha256": first_cat.get("source_sha256", ""),
        "source_metadata": first_cat.get("source_metadata", {}),
        "color_pipeline": color_info,
        "parameters": first_cat.get("parameters", {}),
        "detected_plan_boundaries_seconds": all_boundaries,
        "frame_count": len(all_records),
        "chunk_count": len(loaded_chunks),
        "contact_sheets": pages,
        "frames": all_records,
    }
    write_json(output_dir / "catalog.json", unified)
    _write_editorial_csv(output_dir / "editorial.csv", all_records)
    return unified


def flatten_legacy_stills_dir(film_dir: Path, keep_contact_sheets: bool = False) -> dict[str, Any]:
    """Losslessly convert a legacy chunked Disk 3 folder into a clean flat .webp folder."""
    film_dir = Path(film_dir)
    if not film_dir.is_dir():
        return {"path": str(film_dir), "flattened": False, "reason": "not_found"}

    has_chunks = any(p.is_dir() and _CHUNK_DIR_RE.match(p.name) for p in film_dir.iterdir())
    if not has_chunks and (film_dir / "catalog.json").is_file():
        try:
            cat = json.loads((film_dir / "catalog.json").read_text(encoding="utf-8"))
            return {
                "path": str(film_dir),
                "name": film_dir.name,
                "flattened": False,
                "already_flat": True,
                "frames": int(cat.get("frame_count") or len(cat.get("frames") or [])),
            }
        except (OSError, ValueError):
            pass

    if not is_legacy_chunked_disk3(film_dir):
        return {"path": str(film_dir), "name": film_dir.name, "flattened": False, "reason": "not_legacy"}

    unified = _merge_chunks_flat(film_dir, film_dir, generate_contact_sheets=keep_contact_sheets)

    # Safe cleanup only AFTER unified catalog.json, editorial.csv, and all .webp files are verified in film_dir
    for child in list(film_dir.iterdir()):
        if child.is_dir() and (child.name.startswith("chunk-") or child.name == ".work"):
            shutil.rmtree(child, ignore_errors=True)
    (film_dir / "job.json").unlink(missing_ok=True)
    (film_dir / "batch-decode.log").unlink(missing_ok=True)

    return {
        "path": str(film_dir),
        "name": film_dir.name,
        "flattened": True,
        "frames": unified["frame_count"],
        "chunks_removed": unified["chunk_count"],
    }


def flatten_all_disk3_dirs(disk3_root: Path, keep_contact_sheets: bool = False) -> dict[str, Any]:
    """Scan Disk 3 root and flatten every legacy chunked film folder."""
    disk3_root = Path(disk3_root)
    if not disk3_root.is_dir():
        return {"ok": True, "root": str(disk3_root), "flattened": 0, "already_flat": 0, "errors": [], "items": []}

    items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    flattened_cnt = 0
    already_flat_cnt = 0

    for child in sorted(disk3_root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            res = flatten_legacy_stills_dir(child, keep_contact_sheets=keep_contact_sheets)
            items.append(res)
            if res.get("flattened"):
                flattened_cnt += 1
            elif res.get("already_flat"):
                already_flat_cnt += 1
        except Exception as exc:
            errors.append({"name": child.name, "error": str(exc)})

    return {
        "ok": len(errors) == 0,
        "root": str(disk3_root),
        "flattened": flattened_cnt,
        "already_flat": already_flat_cnt,
        "errors": errors,
        "items": items,
    }


def extract_stills_to_disk3(
    source: Path,
    output_dir: Path,
    resolver: BinaryResolver,
    chunk_seconds: int = 300,
    assume_bt709: bool = True,
    tonemap_hdr: bool = True,
    max_width: int = 1920,
    threshold: float = 0.30,
    start: float = 0.0,
    duration: Optional[float] = None,
    progress_cb: ProgressCb = None,
    cancel_event: Optional[threading.Event] = None,
    only_sharpest: bool = False,
    generate_contact_sheets: bool = False,
    timeout_seconds: int = 2700,
) -> dict[str, Any]:
    """Extract high-res lossless .webp stills directly into `{output_dir}/p0001w01c1.webp`."""
    source = Path(source).resolve()
    output_dir = Path(output_dir).resolve()
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    if not math.isfinite(chunk_seconds) or not 1 <= chunk_seconds <= 600:
        raise ValueError("Chunk duration must be 1-600 seconds")

    fingerprint = compute_fast_media_fingerprint(source)
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Already finalized flat folder with same source fingerprint -> instant return
    flat_catalog = output_dir / "catalog.json"
    if flat_catalog.is_file() and not any(output_dir.glob("chunk-*")):
        try:
            saved_flat = json.loads(flat_catalog.read_text(encoding="utf-8"))
            if (
                saved_flat.get("source_sha256") == fingerprint
                and saved_flat.get("status") in ("completed", "awaiting_visual_review")
                and (saved_flat.get("frames") or [])
            ):
                if progress_cb:
                    progress_cb(100.0, "Стиллы уже готовы (дедуп)")
                return saved_flat
        except (OSError, ValueError):
            pass

    # 2. Legacy chunked folder -> flatten cleanly if completed
    if is_legacy_chunked_disk3(output_dir) and (output_dir / "job.json").is_file():
        try:
            legacy_job = json.loads((output_dir / "job.json").read_text(encoding="utf-8"))
            if legacy_job.get("status") == "awaiting_visual_review":
                flatten_legacy_stills_dir(output_dir, keep_contact_sheets=generate_contact_sheets)
                if flat_catalog.is_file():
                    if progress_cb:
                        progress_cb(100.0, "Стиллы собраны в плоскую папку")
                    return json.loads(flat_catalog.read_text(encoding="utf-8"))
        except Exception:
            pass

    identity = {
        "source": str(source),
        "sha256": fingerprint,
        "chunk_seconds": chunk_seconds,
        "assume_bt709": assume_bt709,
        "max_width": max_width,
        "threshold": threshold,
        "start": start,
        "duration": duration,
        "only_sharpest": bool(only_sharpest),
    }

    work_dir = output_dir / ".work"
    work_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = work_dir / "job.json"

    job: dict[str, Any] = {}
    if checkpoint.exists():
        try:
            saved_job = json.loads(checkpoint.read_text(encoding="utf-8"))
            if saved_job.get("identity") == identity:
                job = saved_job
            else:
                shutil.rmtree(work_dir, ignore_errors=True)
                work_dir.mkdir(parents=True, exist_ok=True)
        except ValueError:
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir.mkdir(parents=True, exist_ok=True)

    if not job:
        metadata = probe_for_stills(source, resolver)
        available = float(metadata["timeline"]["duration_seconds"])
        if available <= 0:
            raise ValueError("Invalid video duration")
        length = available - start if duration is None else min(duration, available - start)
        if not math.isfinite(length) or length <= 0:
            raise ValueError("Invalid duration")
        resilient_color_policy(metadata["streams"][0], resolver, assume_bt709, tonemap_hdr)
        job = {
            "identity": identity,
            "source_metadata": metadata,
            "status": "extracting",
            "start": start,
            "duration": length,
            "chunks": [],
        }
        for index in range(math.ceil(length / chunk_seconds)):
            offset = index * chunk_seconds
            job["chunks"].append(
                {
                    "id": f"chunk-{index + 1:03d}",
                    "start": start + offset,
                    "duration": min(chunk_seconds, length - offset),
                    "status": "pending",
                }
            )
        write_json(checkpoint, job)

    total_chunks = max(1, len(job["chunks"]))
    for idx, chunk in enumerate(job["chunks"]):
        if cancel_event and cancel_event.is_set():
            job["status"] = "interrupted"
            write_json(checkpoint, job)
            raise InterruptedError("Извлечение стиллов остановлено пользователем")

        folder = work_dir / chunk["id"]
        catalog = folder / "catalog.json"
        if catalog.exists():
            try:
                saved = json.loads(catalog.read_text(encoding="utf-8"))
                if (
                    saved.get("source_sha256") == fingerprint
                    and all((folder / f["image"]).is_file() for f in saved.get("frames", []))
                ):
                    chunk.update(status="extracted", candidates=len(saved["frames"]))
                    chunk.pop("error", None)
                    write_json(checkpoint, job)
                    if progress_cb:
                        progress_cb(((idx + 1) / total_chunks) * 95.0, f"Чанк {idx + 1}/{total_chunks} готов (кеш)")
                    continue
            except Exception:
                pass
            shutil.rmtree(folder, ignore_errors=True)
        elif folder.exists():
            shutil.rmtree(folder, ignore_errors=True)

        chunk["status"] = "extracting"
        job["status"] = "extracting"
        write_json(checkpoint, job)
        if progress_cb:
            progress_cb((idx / total_chunks) * 92.0, f"Нарезка стиллов: этап {idx + 1}/{total_chunks}...")

        try:
            result = _extract_chunk(
                path=source,
                output=folder,
                resolver=resolver,
                start=chunk["start"],
                duration=chunk["duration"],
                threshold=threshold,
                max_width=max_width,
                assume_bt709=assume_bt709,
                tonemap_hdr=tonemap_hdr,
                max_window=30.0,
                verified_metadata=job["source_metadata"],
                verified_digest=fingerprint,
                cancel_event=cancel_event,
                only_sharpest=only_sharpest,
                deadline=deadline,
            )
        except Exception as exc:
            chunk["status"] = "failed"
            chunk["error"] = str(exc)
            job["status"] = "interrupted"
            write_json(checkpoint, job)
            raise

        chunk.update(status="extracted", candidates=len(result["frames"]))
        chunk.pop("error", None)
        write_json(checkpoint, job)
        if progress_cb:
            progress_cb(((idx + 1) / total_chunks) * 95.0, f"Этап {idx + 1}/{total_chunks}: {len(result['frames'])} кадров")

    # Flatten all staged chunk frames directly into output_dir with continuous global plan IDs
    if progress_cb:
        progress_cb(97.0, "Сохранение готового набора кадров...")
    unified = _merge_chunks_flat(work_dir, output_dir, generate_contact_sheets=generate_contact_sheets)
    shutil.rmtree(work_dir, ignore_errors=True)
    # Remove any stray legacy chunk-* dirs if replacing an old run
    for child in list(output_dir.iterdir()):
        if child.is_dir() and child.name.startswith("chunk-"):
            shutil.rmtree(child, ignore_errors=True)
    (output_dir / "job.json").unlink(missing_ok=True)
    (output_dir / "batch-decode.log").unlink(missing_ok=True)

    if progress_cb:
        progress_cb(100.0, f"Готово: {unified['frame_count']} стиллов")
    return unified
