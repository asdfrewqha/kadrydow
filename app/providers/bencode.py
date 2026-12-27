"""Pure-Python bencode decoder and .torrent file list inspector."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg", ".vob"}
AUDIO_EXTS = {".mp3", ".flac", ".ape", ".wav", ".ogg", ".opus", ".aac", ".m4a", ".wma"}

SEASON_EP_RE = re.compile(r"(?i)(?:s(\d{1,2})\s*[.\-_ ]?\s*e(\d{1,3})|(\d{1,2})x(\d{1,3}))")
EP_ONLY_RE = re.compile(r"(?i)(?:\bep(?:isode)?\s*[.\-_ ]?(\d{1,3})\b|\bсерия\s*(\d{1,3})\b|[\[\(\s\-_](\d{2,3})[\]\)\s\-_])")
DVD_VOB_RE = re.compile(r"(?i)vts_(\d{2})_(\d)\.vob$")


def bdecode(data: bytes) -> Any:
    """Decode bencoded bytes into Python primitives (int, bytes, list, dict)."""
    pos = 0
    length = len(data)

    def _parse() -> Any:
        nonlocal pos
        if pos >= length:
            raise ValueError("Unexpected end of bencoded data")
        ch = data[pos : pos + 1]
        if ch == b"i":
            end = data.index(b"e", pos + 1)
            num = int(data[pos + 1 : end])
            pos = end + 1
            return num
        if ch == b"l":
            pos += 1
            items = []
            while data[pos : pos + 1] != b"e":
                items.append(_parse())
            pos += 1
            return items
        if ch == b"d":
            pos += 1
            result = {}
            while data[pos : pos + 1] != b"e":
                key = _parse()
                if not isinstance(key, bytes):
                    raise ValueError("Bencode dict key must be bytes")
                result[key] = _parse()
            pos += 1
            return result
        if ch.isdigit():
            colon = data.index(b":", pos)
            size = int(data[pos:colon])
            start = colon + 1
            end = start + size
            if end > length:
                raise ValueError("Truncated bencode byte string")
            pos = end
            return data[start:end]
        raise ValueError(f"Invalid bencode token at offset {pos}: {ch!r}")

    value = _parse()
    return value


@dataclass
class TorrentFileEntry:
    index: int  # 1-based index (matches aria2c --select-file)
    path: str
    size: int
    ext: str
    is_video: bool
    is_audio_only: bool
    is_dvd_vob: bool
    season: Optional[int] = None
    episode: Optional[int] = None


def _decode_str(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _extract_season_episode(path_str: str) -> tuple[Optional[int], Optional[int]]:
    name = Path(path_str).name
    m = SEASON_EP_RE.search(name)
    if m:
        if m.group(1) and m.group(2):
            return int(m.group(1)), int(m.group(2))
        if m.group(3) and m.group(4):
            return int(m.group(3)), int(m.group(4))
    m2 = EP_ONLY_RE.search(name)
    if m2:
        ep = m2.group(1) or m2.group(2) or m2.group(3)
        if ep:
            val = int(ep)
            if 1 <= val <= 500:
                return 1, val
    return None, None


def inspect_torrent_files(torrent_bytes: bytes) -> dict[str, Any]:
    """Parse a .torrent file and classify contained media files."""
    parsed = bdecode(torrent_bytes)
    if not isinstance(parsed, dict) or b"info" not in parsed:
        raise ValueError("Некорректный .torrent файл (нет секции info)")
    info = parsed[b"info"]
    name = _decode_str(info.get(b"name.utf-8") or info.get(b"name") or b"torrent")

    entries: list[TorrentFileEntry] = []
    if b"files" in info:
        for idx, item in enumerate(info[b"files"], start=1):
            parts = [_decode_str(p) for p in (item.get(b"path.utf-8") or item.get(b"path") or [])]
            rel_path = "/".join(parts)
            size = int(item.get(b"length") or 0)
            ext = Path(rel_path).suffix.lower()
            is_sample = "sample" in rel_path.lower() and size < 150 * 1024 * 1024
            is_vob = bool(DVD_VOB_RE.search(rel_path)) and "video_ts" in rel_path.lower()
            is_video = ext in VIDEO_EXTS and not is_sample
            if is_vob and Path(rel_path).name.lower().endswith("_0.vob"):
                # VTS_XX_0.VOB is menu, not main title video
                is_video = False
            is_audio = ext in AUDIO_EXTS
            season, ep = _extract_season_episode(rel_path) if is_video and not is_vob else (None, None)
            entries.append(
                TorrentFileEntry(
                    index=idx,
                    path=rel_path,
                    size=size,
                    ext=ext,
                    is_video=is_video,
                    is_audio_only=is_audio,
                    is_dvd_vob=is_vob and is_video,
                    season=season,
                    episode=ep,
                )
            )
    else:
        size = int(info.get(b"length") or 0)
        ext = Path(name).suffix.lower()
        is_video = ext in VIDEO_EXTS
        is_audio = ext in AUDIO_EXTS
        season, ep = _extract_season_episode(name) if is_video else (None, None)
        entries.append(
            TorrentFileEntry(
                index=1,
                path=name,
                size=size,
                ext=ext,
                is_video=is_video,
                is_audio_only=is_audio,
                is_dvd_vob=False,
                season=season,
                episode=ep,
            )
        )

    video_files = [e for e in entries if e.is_video]
    dvd_vobs = [e for e in video_files if e.is_dvd_vob]
    regular_videos = [e for e in video_files if not e.is_dvd_vob]

    # Pick main DVD title set (largest total VTS_XX_*.VOB group)
    dvd_main_group: list[TorrentFileEntry] = []
    if dvd_vobs and not regular_videos:
        groups: dict[str, list[TorrentFileEntry]] = {}
        for v in dvd_vobs:
            m = DVD_VOB_RE.search(v.path)
            if m:
                groups.setdefault(m.group(1), []).append(v)
        if groups:
            best_title = max(groups.values(), key=lambda g: sum(x.size for x in g))
            dvd_main_group = sorted(best_title, key=lambda x: x.path.lower())

    is_series = False
    if len(regular_videos) >= 2:
        ep_hits = sum(1 for v in regular_videos if v.episode is not None)
        if ep_hits >= 2:
            is_series = True

    return {
        "name": name,
        "entries": entries,
        "video_files": video_files,
        "regular_videos": sorted(regular_videos, key=lambda e: (e.season or 1, e.episode or 0, e.path.lower())),
        "dvd_main_group": dvd_main_group,
        "audio_only_count": sum(1 for e in entries if e.is_audio_only),
        "has_video": bool(video_files),
        "is_dvd": bool(dvd_main_group) and not regular_videos,
        "is_series": is_series,
    }


def is_torrent_bytes(data: bytes) -> bool:
    """Return True if raw bytes are a valid bencoded .torrent dictionary with an info section."""
    if not data or not data.startswith(b"d"):
        return False
    try:
        parsed = bdecode(data)
        return isinstance(parsed, dict) and isinstance(parsed.get(b"info"), dict)
    except Exception:
        return False


def extract_torrent_metadata(data: bytes, filename: str = "") -> dict[str, str]:
    """Extract RuTracker topic_id (from comment/publisher-url or filename) and torrent name."""
    topic_id = ""
    name = ""
    try:
        parsed = bdecode(data)
        if isinstance(parsed, dict):
            info = parsed.get(b"info")
            if isinstance(info, dict):
                name = _decode_str(info.get(b"name.utf-8") or info.get(b"name") or b"").strip()
            for key in (b"comment.utf-8", b"comment", b"publisher-url"):
                raw_val = parsed.get(key)
                if isinstance(raw_val, bytes):
                    txt = _decode_str(raw_val)
                    m = re.search(r"viewtopic\.php\?t=(\d+)", txt, re.IGNORECASE)
                    if m:
                        topic_id = m.group(1)
                        break
    except Exception:
        pass

    if not topic_id and filename:
        m = re.search(r"(?:^|[._\-t\[])(\d{4,10})(?=\.torrent$|[._\-\]]|$)", filename.lower())
        if m:
            topic_id = m.group(1)

    return {"topic_id": topic_id, "name": name}
