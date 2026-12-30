"""Task queue, logs, bulk actions, and start/pause control routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.deps import get_db, get_worker, get_ws_hub
from app.models import BulkTaskActionRequest

router = APIRouter()


@router.get("/api/tasks")
async def api_list_tasks(
    request: Request,
    stage: str = Query(default="all"),
    provider: str = Query(default="all"),
    search: str = Query(default=""),
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
):
    db = get_db(request)
    worker = get_worker(request)
    tasks = db.list_tasks(stage=stage, provider=provider, search=search, limit=limit, offset=offset)
    filtered_total = db.count_tasks(stage=stage, provider=provider, search=search)
    return {
        "tasks": [t.model_dump() for t in tasks],
        "filtered_total": filtered_total,
        "counts": db.task_counts(),
        "queue": worker.state_dict(),
    }


@router.post("/api/tasks/bulk")
async def api_bulk_tasks(request: Request, req: BulkTaskActionRequest):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    affected = db.bulk_update_tasks(req.task_ids, req.action)
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {
        "ok": True,
        "action": req.action,
        "affected": affected,
        "counts": db.task_counts(),
    }


@router.get("/api/tasks/{task_id}")
async def api_get_task(request: Request, task_id: int):
    task = get_db(request).get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return task.model_dump()


@router.get("/api/tasks/{task_id}/logs")
async def api_task_logs(request: Request, task_id: int):
    db = get_db(request)
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {"task": task.model_dump(), "logs": db.get_logs(task_id)}


@router.post("/api/tasks/{task_id}/retry")
async def api_retry_task(request: Request, task_id: int):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    task = db.retry_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    await ws_hub.broadcast({"type": "task_updated", "task": task.model_dump()})
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return task.model_dump()


@router.post("/api/tasks/{task_id}/skip")
async def api_skip_task(request: Request, task_id: int):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    task = db.update_task(task_id, stage="skipped", message="Пропущено вручную")
    if not task:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    await ws_hub.broadcast({"type": "task_updated", "task": task.model_dump()})
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return task.model_dump()


@router.delete("/api/tasks/{task_id}")
async def api_delete_task(request: Request, task_id: int):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    ok = db.delete_task(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {"ok": True}


@router.post("/api/queue/start")
async def api_queue_start(request: Request):
    worker = get_worker(request)
    await worker.start()
    return {"ok": True, "queue": worker.state_dict()}


@router.post("/api/queue/pause")
async def api_queue_pause(request: Request):
    worker = get_worker(request)
    await worker.pause()
    return {"ok": True, "queue": worker.state_dict()}


@router.post("/api/queue/retry-failed")
async def api_queue_retry_failed(request: Request):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    count = db.retry_all_failed()
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {"ok": True, "retried": count, "counts": db.task_counts()}


@router.post("/api/queue/clear-completed")
async def api_queue_clear_completed(request: Request):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    count = db.clear_completed()
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {"ok": True, "removed": count, "counts": db.task_counts()}


@router.post("/api/queue/clear-all")
async def api_queue_clear_all(request: Request):
    db = get_db(request)
    worker = get_worker(request)
    ws_hub = get_ws_hub(request)
    await worker.pause()
    count = db.clear_all_tasks()
    await ws_hub.broadcast({"type": "queue_state", "state": worker.state_dict()})
    return {"ok": True, "removed": count, "counts": db.task_counts()}
