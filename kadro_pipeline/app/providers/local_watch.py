"""Local Disk 1 lookup provider (detects pre-existing source files dropped onto Disk 1)."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from app.csv_parser import VIDEO_EXTENSIONS


def find_existing_disk1_source(disk1_path: str, item_id: str) -> Optional[Path]:
    """Return existing source video path on Disk 1 for item_id if present and non-empty."""
    if not disk1_path:
        return None
    d1 = Path(disk1_path)
    if not d1.is_dir():
        return None
    for ext in VIDEO_EXTS_ORDER:
        candidate = d1 / f"{item_id}{ext}"
        try:
            if candidate.is_file() and candidate.stat().st_size > 1024:
                return candidate.resolve()
        except OSError:
            continue
    return None


VIDEO_EXTS_ORDER = tuple(VIDEO_EXTENSIONS)
