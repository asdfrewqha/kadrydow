"""Single source of truth for Disk 1 / Disk 2 / Disk 3 file readiness and deduplication checks."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from app.config import normalize_runtime_path
from app.models import AppSettings

VIDEO_EXTENSIONS: tuple[str, ...] = (
    ".mp4",
    ".mkv",
    ".mov",
    ".avi",
    ".m4v",
    ".ts",
    ".m2ts",
    ".webm",
    ".wmv",
    ".mpg",
    ".mpeg",
    ".vob",
)


def is_disk2_ready(mp4_path: Path) -> bool:
    """Return True if Disk 2 transcoded MP4 exists and is non-trivial."""
    try:
        return mp4_path.is_file() and mp4_path.stat().st_size > 1024
    except OSError:
        return False


def is_disk3_ready(stills_dir: Path) -> bool:
    """Return True if Disk 3 holds a complete flat stills folder OR a legacy chunked job."""
    if not stills_dir.is_dir():
        return False

    # 1. Preferred flat layout: catalog.json + .webp stills directly in stills_dir
    catalog_file = stills_dir / "catalog.json"
    if catalog_file.is_file():
        try:
            cat = json.loads(catalog_file.read_text(encoding="utf-8"))
            status = cat.get("status")
            frames = cat.get("frames") or []
            if status in ("completed", "awaiting_visual_review") and isinstance(frames, list) and frames:
                first_img = stills_dir / str(frames[0].get("image") or "")
                last_img = stills_dir / str(frames[-1].get("image") or "")
                if first_img.is_file() and last_img.is_file():
                    return True
        except (OSError, ValueError, TypeError):
            pass

    # 2. Backward-compatible legacy chunked layout: job.json with awaiting_visual_review
    job_file = stills_dir / "job.json"
    if job_file.is_file():
        try:
            job = json.loads(job_file.read_text(encoding="utf-8"))
            return job.get("status") == "awaiting_visual_review"
        except (OSError, ValueError, TypeError):
            return False

    return False


def is_legacy_chunked_disk3(stills_dir: Path) -> bool:
    """Return True if stills_dir contains legacy chunk-* subfolders or root job.json."""
    if not stills_dir.is_dir():
        return False
    if (stills_dir / "catalog.json").is_file() and not any(stills_dir.glob("chunk-*")):
        return False
    return (stills_dir / "job.json").is_file() or any(
        p.is_dir() for p in stills_dir.glob("chunk-*")
    )


def check_item_disk_state(item_id: str, settings: Optional[AppSettings]) -> dict[str, bool]:
    """Check whether Disk 1 source, Disk 2 MP4, and Disk 3 stills already exist."""
    if not settings:
        return {"disk1": False, "disk2": False, "disk3": False, "completed": False}

    has_d1 = False
    d1_str = normalize_runtime_path(settings.disk1_path)
    if d1_str:
        d1 = Path(d1_str)
        if d1.is_dir():
            for ext in VIDEO_EXTENSIONS:
                cand = d1 / f"{item_id}{ext}"
                try:
                    if cand.is_file() and cand.stat().st_size > 1024:
                        has_d1 = True
                        break
                except OSError:
                    continue

    d2_str = normalize_runtime_path(settings.disk2_path)
    has_d2 = is_disk2_ready(Path(d2_str) / f"{item_id}.mp4") if d2_str else False

    d3_str = normalize_runtime_path(settings.disk3_path)
    has_d3 = is_disk3_ready(Path(d3_str) / item_id) if d3_str else False

    return {
        "disk1": has_d1,
        "disk2": has_d2,
        "disk3": has_d3,
        "completed": has_d2 and has_d3,
    }
