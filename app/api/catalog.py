"""CSV catalog, preview/import, .torrent upload/sync, Disk 3 flattener, and test dataset routes."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile

from app.api.deps import get_db, get_torrents_dir, get_worker, get_ws_hub
from app.config import BinaryResolver, normalize_runtime_path
from app.csv_parser import parse_csv_bytes, parse_csv_file
from app.media.stills_extractor import flatten_all_disk3_dirs
from app.media.test_dataset import generate_local_test_dataset
from app.providers.bencode import extract_torrent_metadata, is_torrent_bytes
from app.services.catalog_service import (
    ingest_single_torrent,
    list_catalog,
    resolve_csv_dirs,
    safe_csv_path,
    save_uploaded_csv,
)

router = APIRouter()


@router.get("/api/csv/catalog")
async def api_csv_catalog():
    return await asyncio.to_thread(list_catalog)


@router.get("/api/csv/workspace-files")
async def api_csv_workspace_files():
    cat = await asyncio.to_thread(list_catalog)
    return {"files": cat["builtin"] + cat["user"]}


@router.delete("/api/csv/catalog/{filename}")
async def api_delete_user_csv(filename: str):
    presets_dir, user_dir = resolve_csv_dirs()
    clean_name = Path(filename).name
    if (presets_dir / clean_name).is_file() and not (user_dir / clean_name).is_file():
        raise HTTPException(status_code=400, detail="Стартовый встроенный CSV нельзя удалить.")
    target = (user_dir / clean_name).resolve()
    if target.parent != user_dir.resolve() or not target.is_file():
        raise HTTPException(status_code=404, detail="Пользовательский CSV не найден.")
    target.unlink()
    return {"ok": True, "catalog": list_catalog()}


@router.post("/api/csv/preview")
async def api_csv_preview(
    request: Request,
    file: Optional[UploadFile] = File(default=None),
    catalog_file: Optional[str] = Form(default=None),
    catalog_source: str = Form(default=""),
    workspace_file: Optional[str] = Form(default=None),
    save_to_library: bool = Form(default=True),
):
    cfg = get_db(request).get_settings()
    saved_name = ""
    if file is not None:
        raw = await file.read()
        fname = file.filename or "upload.csv"
        try:
            preview, _ = await asyncio.to_thread(parse_csv_bytes, raw, fname, cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if save_to_library:
            saved_name = await asyncio.to_thread(save_uploaded_csv, fname, raw)
            preview.filename = saved_name
        result = preview.model_dump()
        if saved_name:
            result["saved_to_library"] = saved_name
        return result
    target_name = catalog_file or workspace_file
    if target_name:
        target, _kind = safe_csv_path(target_name, source=catalog_source)
        try:
            preview, _ = await asyncio.to_thread(parse_csv_file, target, cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return preview.model_dump()
    raise HTTPException(status_code=400, detail="Передайте CSV файл или выберите его из каталога")


@router.post("/api/csv/import")
async def api_csv_import(
    request: Request,
    file: Optional[UploadFile] = File(default=None),
    catalog_file: Optional[str] = Form(default=None),
    catalog_source: str = Form(default=""),
    workspace_file: Optional[str] = Form(default=None),
    include_needs_check: bool = Form(default=True),
    skip_already_completed: bool = Form(default=True),
    save_to_library: bool = Form(default=True),
):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    cfg = db.get_settings()
    if file is not None:
        raw = await file.read()
        fname = file.filename or "upload.csv"
        try:
            preview, rows = await asyncio.to_thread(parse_csv_bytes, raw, fname, cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if save_to_library:
            fname = await asyncio.to_thread(save_uploaded_csv, fname, raw)
            preview.filename = fname
    elif catalog_file or workspace_file:
        target, _kind = safe_csv_path(catalog_file or workspace_file or "", source=catalog_source)
        fname = target.name
        try:
            preview, rows = await asyncio.to_thread(parse_csv_file, target, cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        raise HTTPException(status_code=400, detail="Не указан CSV файл для импорта")

    allowed = {"ready_verified"}
    if include_needs_check:
        allowed.add("ready_needs_check")
    selected = [r for r in rows if r.classification in allowed]
    batch_id = db.create_batch(fname, preview.detected_schema, preview.total_rows, len(selected))
    added, skipped = await asyncio.to_thread(db.add_tasks_from_csv, selected, batch_id, skip_already_completed)
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {
        "ok": True,
        "batch_id": batch_id,
        "filename": fname,
        "added": added,
        "skipped": skipped,
        "counts": db.task_counts(),
        "preview_counts": preview.counts,
        "catalog": list_catalog(),
    }


@router.post("/api/csv/import-all-presets")
async def api_csv_import_all_presets(
    request: Request,
    include_needs_check: bool = Form(default=True),
    skip_already_completed: bool = Form(default=True),
):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    cfg = db.get_settings()
    presets_dir, _user_dir = resolve_csv_dirs()
    allowed = {"ready_verified"}
    if include_needs_check:
        allowed.add("ready_needs_check")

    def _run_import() -> tuple[int, int, list[str]]:
        total_added = 0
        total_skipped = 0
        imported_files: list[str] = []
        if presets_dir.is_dir():
            for p in sorted(presets_dir.glob("*.csv")):
                if p.name.startswith("0_Тестовый_"):
                    continue
                preview, rows = parse_csv_file(p, settings=cfg)
                selected = [r for r in rows if r.classification in allowed]
                batch_id = db.create_batch(p.name, preview.detected_schema, preview.total_rows, len(selected))
                added, skipped = db.add_tasks_from_csv(
                    selected, batch_id=batch_id, skip_already_completed=skip_already_completed
                )
                total_added += added
                total_skipped += skipped
                imported_files.append(p.name)
        return total_added, total_skipped, imported_files

    total_added, total_skipped, imported_files = await asyncio.to_thread(_run_import)
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {
        "ok": True,
        "files": imported_files,
        "added": total_added,
        "skipped": total_skipped,
        "counts": db.task_counts(),
    }


@router.post("/api/stills/flatten-disk3")
async def api_flatten_disk3(request: Request):
    cfg = get_db(request).get_settings()
    d3_str = normalize_runtime_path(cfg.disk3_path)
    if not d3_str:
        raise HTTPException(status_code=400, detail="Сначала выберите Диск 3 в Шаге 1.")
    return await asyncio.to_thread(flatten_all_disk3_dirs, Path(d3_str), cfg.stills_contact_sheets)


@router.post("/api/test-dataset/generate")
async def api_generate_test_dataset(
    request: Request,
    duration_sec: float = Query(default=6.0, ge=3.0, le=15.0),
):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    cfg = db.get_settings()
    d1_str = normalize_runtime_path(cfg.disk1_path)
    if not d1_str:
        raise HTTPException(status_code=400, detail="Сначала выберите Диск 1 в Шаге 1.")
    resolver = BinaryResolver(cfg)
    if not resolver.ffmpeg or not resolver.ffprobe:
        raise HTTPException(
            status_code=400,
            detail="FFmpeg/FFprobe не найдены. Нажмите «Установить» в шапке.",
        )
    try:
        files_meta, rows = await asyncio.to_thread(
            generate_local_test_dataset,
            Path(d1_str),
            resolver,
            duration_sec,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Ошибка генерации тестового набора: {exc}")

    added = 0
    requeued = 0
    for r in rows:
        existing = db.get_task_by_item_id(r.item_id)
        if existing is not None:
            db.update_task(
                existing.id,
                stage="queued",
                download_progress=100.0,
                transcode_progress=0.0,
                stills_progress=0.0,
                error="",
                retries=0,
                source_deleted=False,
                message=r.reason,
            )
            requeued += 1
        else:
            a, _ = db.add_tasks_from_csv([r], skip_already_completed=False)
            added += a

    total_mb = round(sum(float(f["size_mb"]) for f in files_meta), 2)
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {
        "ok": True,
        "disk1_path": d1_str,
        "total_size_mb": total_mb,
        "count": len(files_meta),
        "added": added,
        "requeued": requeued,
        "files": files_meta,
        "counts": db.task_counts(),
    }


@router.post("/api/torrents/upload")
async def api_torrents_upload(request: Request, files: list[UploadFile] = File(...)):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    torrents_dir = get_torrents_dir(request)
    cfg = db.get_settings()

    saved: list[str] = []
    items: list[dict[str, Any]] = []
    requeued = 0
    created = 0
    already_queued = 0
    invalid = 0

    for uf in files:
        raw_name = Path(uf.filename or "upload.torrent").name
        data = await uf.read()
        res = await asyncio.to_thread(ingest_single_torrent, raw_name, data, db, cfg, torrents_dir, True)
        if not res.get("valid"):
            invalid += 1
            continue
        saved.append(res["saved_name"])
        items.append({"item_id": res["item_id"], "title": res["title"], "action": res["action"]})
        if res["action"] == "created":
            created += 1
        elif res["action"] == "requeued":
            requeued += 1
        elif res["action"] == "already_queued":
            already_queued += 1

    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {
        "ok": True,
        "saved": saved,
        "requeued": requeued,
        "created": created,
        "already_queued": already_queued,
        "invalid": invalid,
        "items": items,
        "counts": db.task_counts(),
    }


@router.post("/api/torrents/sync")
async def api_torrents_sync(request: Request):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    torrents_dir = get_torrents_dir(request)
    cfg = db.get_settings()

    def _run_sync() -> dict[str, Any]:
        scanned = 0
        created = 0
        requeued = 0
        already_queued = 0
        items: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        if torrents_dir.is_dir():
            for p in sorted(torrents_dir.glob("*.torrent")):
                try:
                    data = p.read_bytes()
                except OSError:
                    continue
                if not is_torrent_bytes(data):
                    continue
                scanned += 1
                meta = extract_torrent_metadata(data, p.name)
                dedup_key = meta.get("topic_id") or hashlib.sha1(data).hexdigest()
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                res = ingest_single_torrent(p.name, data, db, cfg, torrents_dir, save_file=False)
                if not res.get("valid"):
                    continue
                items.append({"item_id": res["item_id"], "title": res["title"], "action": res["action"]})
                if res["action"] == "created":
                    created += 1
                elif res["action"] == "requeued":
                    requeued += 1
                elif res["action"] == "already_queued":
                    already_queued += 1
        return {
            "scanned": scanned,
            "created": created,
            "requeued": requeued,
            "already_queued": already_queued,
            "items": items,
        }

    out = await asyncio.to_thread(_run_sync)
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {"ok": True, **out, "counts": db.task_counts()}
