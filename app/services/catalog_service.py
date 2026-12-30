"""Built-in + user CSV catalog management, topic index cache, and .torrent ingestion."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException

from app.config import sanitize_filename
from app.csv_parser import parse_csv_file
from app.db import PipelineDB
from app.models import ParsedCsvRow
from app.providers.bencode import extract_torrent_metadata, is_torrent_bytes

_TOPIC_INDEX_LOCK = threading.Lock()
_TOPIC_INDEX_STAMP: tuple[tuple[str, int, int], ...] = ()
_TOPIC_INDEX_MAP: dict[str, ParsedCsvRow] = {}


def resolve_csv_dirs() -> tuple[Path, Path]:
    """Read PRESETS_CSV_DIR and USER_CSV_DIR dynamically from app.main so test monkeypatches apply."""
    import app.main as main_mod

    return main_mod.PRESETS_CSV_DIR, main_mod.USER_CSV_DIR


def safe_csv_path(filename: str, source: str = "") -> tuple[Path, str]:
    """Resolve a CSV path safely inside PRESETS_CSV_DIR or USER_CSV_DIR."""
    presets_dir, user_dir = resolve_csv_dirs()
    clean_name = Path(filename).name
    if source == "builtin":
        target = (presets_dir / clean_name).resolve()
        if target.parent == presets_dir.resolve() and target.is_file():
            return target, "builtin"
    elif source == "user":
        target = (user_dir / clean_name).resolve()
        if target.parent == user_dir.resolve() and target.is_file():
            return target, "user"
    else:
        for base, kind in ((user_dir, "user"), (presets_dir, "builtin")):
            target = (base / clean_name).resolve()
            if target.parent == base.resolve() and target.is_file():
                return target, kind
    raise HTTPException(status_code=404, detail=f"CSV файл не найден: {clean_name}")


def save_uploaded_csv(filename: str, raw: bytes) -> str:
    _presets_dir, user_dir = resolve_csv_dirs()
    user_dir.mkdir(parents=True, exist_ok=True)
    stem = sanitize_filename(Path(filename).stem, max_len=100)
    safe_name = f"{stem}.csv"
    target = (user_dir / safe_name).resolve()
    if target.parent != user_dir.resolve():
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    target.write_bytes(raw)
    return safe_name


def list_catalog() -> dict[str, list[dict[str, Any]]]:
    presets_dir, user_dir = resolve_csv_dirs()
    builtin: list[dict[str, Any]] = []
    if presets_dir.is_dir():
        for p in sorted(presets_dir.glob("*.csv")):
            try:
                builtin.append(
                    {"name": p.name, "size_kb": round(p.stat().st_size / 1024, 1), "source": "builtin", "deletable": False}
                )
            except OSError:
                continue
    user: list[dict[str, Any]] = []
    if user_dir.is_dir():
        for p in sorted(user_dir.glob("*.csv")):
            try:
                user.append(
                    {"name": p.name, "size_kb": round(p.stat().st_size / 1024, 1), "source": "user", "deletable": True}
                )
            except OSError:
                continue
    return {"builtin": builtin, "user": user}


def migrate_misplaced_torrents(torrents_dir: Path) -> int:
    """Move any .torrent files mistakenly saved as .csv into torrents_dir and remove the bogus .csv."""
    _presets_dir, user_dir = resolve_csv_dirs()
    moved = 0
    if not user_dir.is_dir():
        return 0
    torrents_dir.mkdir(parents=True, exist_ok=True)
    for p in list(user_dir.glob("*.csv")):
        try:
            raw = p.read_bytes()
            if not is_torrent_bytes(raw):
                continue
            meta = extract_torrent_metadata(raw, p.name)
            tid = meta.get("topic_id") or ""
            dest_name = f"t{tid}.torrent" if tid else f"{sanitize_filename(p.stem, max_len=100)}.torrent"
            dest = torrents_dir / dest_name
            if not dest.exists():
                dest.write_bytes(raw)
            p.unlink(missing_ok=True)
            moved += 1
        except OSError:
            continue
    return moved


def get_topic_csv_index(settings: Any) -> dict[str, ParsedCsvRow]:
    """Cached topic_id -> ParsedCsvRow index across user + built-in CSVs (invalidated by paths, mtime, size)."""
    global _TOPIC_INDEX_STAMP, _TOPIC_INDEX_MAP
    presets_dir, user_dir = resolve_csv_dirs()
    files: list[Path] = []
    for base in (user_dir, presets_dir):
        if base.is_dir():
            files.extend(sorted(base.glob("*.csv")))
    stamp_parts: list[tuple[str, int, int]] = []
    for p in files:
        try:
            st = p.stat()
            stamp_parts.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    stamp = tuple(stamp_parts)
    with _TOPIC_INDEX_LOCK:
        if stamp == _TOPIC_INDEX_STAMP:
            return _TOPIC_INDEX_MAP
        index: dict[str, ParsedCsvRow] = {}
        for p in files:
            try:
                _prev, rows = parse_csv_file(p, settings=settings)
            except Exception:
                continue
            for r in rows:
                if r.source_id and r.source_id not in index:
                    index[r.source_id] = r
        _TOPIC_INDEX_STAMP = stamp
        _TOPIC_INDEX_MAP = index
        return _TOPIC_INDEX_MAP


def find_csv_row_for_topic(topic_id: str, settings: Any) -> Optional[ParsedCsvRow]:
    if not topic_id:
        return None
    return get_topic_csv_index(settings).get(topic_id)


def ingest_single_torrent(
    raw_name: str,
    data: bytes,
    db: PipelineDB,
    cfg: Any,
    torrents_dir: Path,
    save_file: bool = True,
) -> dict[str, Any]:
    """Validate, optionally save, and enqueue/requeue a single .torrent file."""
    if not is_torrent_bytes(data):
        return {"valid": False}

    meta = extract_torrent_metadata(data, raw_name)
    topic_id = meta.get("topic_id") or ""
    stem_safe = sanitize_filename(Path(raw_name).stem, max_len=100)
    dest_name = f"t{topic_id}.torrent" if topic_id else f"{stem_safe}.torrent"

    if save_file:
        torrents_dir.mkdir(parents=True, exist_ok=True)
        dest = (torrents_dir / dest_name).resolve()
        if dest.parent != torrents_dir.resolve():
            return {"valid": False}
        dest.write_bytes(data)

    csv_row = find_csv_row_for_topic(topic_id, cfg) if topic_id else None
    expected_item_id = csv_row.item_id if csv_row else stem_safe

    matched_task = db.find_task_for_torrent(topic_id, (expected_item_id, stem_safe))

    if matched_task is not None:
        if matched_task.stage in ("failed", "paused", "skipped"):
            db.retry_task(matched_task.id)
            return {
                "valid": True,
                "saved_name": dest_name,
                "action": "requeued",
                "item_id": matched_task.item_id,
                "title": matched_task.title,
            }
        return {
            "valid": True,
            "saved_name": dest_name,
            "action": "already_queued",
            "item_id": matched_task.item_id,
            "title": matched_task.title,
        }

    if csv_row is not None:
        row = csv_row.model_copy(update={"classification": "ready_verified", "already_completed": False})
    else:
        standalone_id = topic_id or stem_safe
        row = ParsedCsvRow(
            row_number=0,
            certificate_number=stem_safe,
            item_id=stem_safe,
            title=meta.get("name") or stem_safe,
            provider="rutracker",
            source_id=standalone_id,
            source_url=f"https://rutracker.org/forum/viewtopic.php?t={topic_id}" if topic_id else "",
            classification="ready_verified",
            reason="Добавлено из .torrent файла",
        )
    added, _ = db.add_tasks_from_csv([row], skip_already_completed=False)
    return {
        "valid": True,
        "saved_name": dest_name,
        "action": "created" if added else "already_queued",
        "item_id": row.item_id,
        "title": row.title,
    }
