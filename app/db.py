"""SQLite WAL persistent store for settings, CSV batches, tasks, and logs."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from app.config import default_disk_paths, get_db_path, normalize_runtime_path
from app.models import AppSettings, ParsedCsvRow, TaskRecord

_ACTIVE_STAGES = ("downloading", "transcoding", "extracting", "cleaning")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class PipelineDB:
    def __init__(self, db_path: Optional[Path] = None, recover_on_init: bool = True):
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._last_ts: str = ""
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=30000;")
            if os.environ.get("KADRO_DOCKER") == "1":
                try:
                    self._conn.execute("PRAGMA journal_mode=TRUNCATE;")
                except sqlite3.OperationalError:
                    self._conn.execute("PRAGMA journal_mode=DELETE;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
                self._conn.execute("PRAGMA temp_store=MEMORY;")
            else:
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()
            if recover_on_init:
                self._recover_interrupted_tasks()

    def _now(self) -> str:
        """Generate strictly monotonic UTC ISO-8601 timestamps (microsecond precision)."""
        with self._lock:
            ts = _utc_now()
            if self._last_ts and ts <= self._last_ts:
                prev = datetime.fromisoformat(self._last_ts)
                ts = (prev + timedelta(microseconds=1)).isoformat(timespec="microseconds")
            self._last_ts = ts
            return ts

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings_kv (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                schema_name TEXT DEFAULT '',
                total_rows INTEGER DEFAULT 0,
                imported_rows INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER REFERENCES batches(id) ON DELETE SET NULL,
                item_id TEXT NOT NULL UNIQUE,
                certificate_number TEXT NOT NULL,
                title TEXT NOT NULL,
                original_title TEXT DEFAULT '',
                year INTEGER,
                is_series INTEGER DEFAULT 0,
                season INTEGER,
                episode INTEGER,
                provider TEXT NOT NULL,
                source_url TEXT DEFAULT '',
                source_id TEXT DEFAULT '',
                status_raw TEXT DEFAULT '',
                classification TEXT DEFAULT 'ready_verified',
                stage TEXT DEFAULT 'queued',
                download_progress REAL DEFAULT 0.0,
                transcode_progress REAL DEFAULT 0.0,
                stills_progress REAL DEFAULT 0.0,
                message TEXT DEFAULT '',
                error TEXT DEFAULT '',
                retries INTEGER DEFAULT 0,
                source_path TEXT DEFAULT '',
                disk2_path TEXT DEFAULT '',
                disk3_dir TEXT DEFAULT '',
                source_deleted INTEGER DEFAULT 0,
                was_hdr INTEGER DEFAULT 0,
                has_audio INTEGER DEFAULT 1,
                parent_task_id INTEGER,
                episode_meta_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_stage ON tasks(stage);
            CREATE INDEX IF NOT EXISTS idx_tasks_cert ON tasks(certificate_number);
            CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at);
            CREATE INDEX IF NOT EXISTS idx_tasks_provider ON tasks(provider);

            CREATE TABLE IF NOT EXISTS task_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                level TEXT DEFAULT 'INFO',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS worker_heartbeats (
                role TEXT PRIMARY KEY,
                info_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def _recover_interrupted_tasks(self) -> None:
        now = self._now()
        self._conn.execute(
            """
            UPDATE tasks
            SET stage = 'queued',
                message = 'Восстановлено после перезапуска',
                updated_at = ?
            WHERE stage = 'downloading'
            """,
            (now,),
        )
        self._conn.execute(
            """
            UPDATE tasks
            SET stage = 'downloaded',
                message = 'Восстановлено (готово к перекодированию)',
                updated_at = ?
            WHERE stage = 'transcoding'
            """,
            (now,),
        )
        self._conn.execute(
            """
            UPDATE tasks
            SET stage = 'transcoded',
                message = 'Восстановлено (готово к нарезке стиллов)',
                updated_at = ?
            WHERE stage IN ('extracting', 'cleaning')
            """,
            (now,),
        )
        self._conn.commit()

    # Settings
    def get_settings(self) -> AppSettings:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM settings_kv WHERE key = 'app'").fetchone()
            if not row:
                d1, d2, d3 = default_disk_paths()
                settings = AppSettings(disk1_path=d1, disk2_path=d2, disk3_path=d3)
                self.save_settings(settings)
                return settings
            try:
                settings = AppSettings.model_validate_json(row["value_json"])
            except Exception:
                d1, d2, d3 = default_disk_paths()
                settings = AppSettings(disk1_path=d1, disk2_path=d2, disk3_path=d3)
            # Normalize saved disk paths across Windows Docker (/host_drives/<letter>) and macOS/Linux Docker
            import re as _re
            from app.config import is_windows as _is_windows

            defaults = default_disk_paths()
            has_host_drives = Path("/host_drives").is_dir()
            for idx, field_name in enumerate(("disk1_path", "disk2_path", "disk3_path")):
                cur = (getattr(settings, field_name) or "").strip()
                if cur in ("/disks/disk1", "/disks/disk2", "/disks/disk3") and not Path(cur).is_dir():
                    setattr(settings, field_name, defaults[idx])
                elif cur:
                    norm = normalize_runtime_path(cur)
                    if not _is_windows() and not has_host_drives:
                        if norm.startswith("/host_drives/") or _re.match(r"^[a-zA-Z]:[\\/]", norm):
                            norm = defaults[idx]
                    setattr(settings, field_name, norm)
            return settings

    def save_settings(self, settings: AppSettings) -> AppSettings:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings_kv(key, value_json)
                VALUES ('app', ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                """,
                (settings.model_dump_json(),),
            )
            self._conn.commit()
            return settings

    # Batches
    def create_batch(self, filename: str, schema_name: str, total_rows: int, imported_rows: int) -> int:
        with self._lock:
            now = self._now()
            cur = self._conn.execute(
                "INSERT INTO batches(filename, schema_name, total_rows, imported_rows, created_at) VALUES (?, ?, ?, ?, ?)",
                (filename, schema_name, total_rows, imported_rows, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    # Row conversion
    def _row_to_task(self, row: sqlite3.Row) -> TaskRecord:
        try:
            ep_meta = json.loads(row["episode_meta_json"] or "{}")
        except ValueError:
            ep_meta = {}
        return TaskRecord(
            id=int(row["id"]),
            batch_id=row["batch_id"],
            item_id=row["item_id"],
            certificate_number=row["certificate_number"],
            title=row["title"],
            original_title=row["original_title"] or "",
            year=row["year"],
            is_series=bool(row["is_series"]),
            season=row["season"],
            episode=row["episode"],
            provider=row["provider"],
            source_url=row["source_url"] or "",
            source_id=row["source_id"] or "",
            status_raw=row["status_raw"] or "",
            classification=row["classification"] or "ready_verified",
            stage=row["stage"],
            download_progress=float(row["download_progress"] or 0.0),
            transcode_progress=float(row["transcode_progress"] or 0.0),
            stills_progress=float(row["stills_progress"] or 0.0),
            message=row["message"] or "",
            error=row["error"] or "",
            retries=int(row["retries"] or 0),
            source_path=row["source_path"] or "",
            disk2_path=row["disk2_path"] or "",
            disk3_dir=row["disk3_dir"] or "",
            source_deleted=bool(row["source_deleted"]),
            was_hdr=bool(row["was_hdr"]),
            has_audio=bool(row["has_audio"]),
            parent_task_id=row["parent_task_id"],
            episode_meta=ep_meta,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def add_tasks_from_csv(
        self,
        rows: list[ParsedCsvRow],
        batch_id: Optional[int] = None,
        skip_already_completed: bool = True,
    ) -> tuple[int, int]:
        """Insert parsed rows into queue; returns (added_count, skipped_dup_count)."""
        added = 0
        skipped = 0
        with self._lock:
            now = self._now()
            for r in rows:
                stage = "skipped" if (skip_already_completed and r.already_completed) else "queued"
                msg = "Уже готово на Дисках 2 и 3" if stage == "skipped" else "В очереди"
                d2_p = 100.0 if r.has_disk2_video else 0.0
                d3_p = 100.0 if r.has_disk3_stills else 0.0
                d1_p = 100.0 if (r.has_disk1_source or stage == "skipped") else 0.0
                try:
                    self._conn.execute(
                        """
                        INSERT INTO tasks(
                            batch_id, item_id, certificate_number, title, original_title, year,
                            is_series, provider, source_url, source_id, status_raw, classification,
                            stage, download_progress, transcode_progress, stills_progress,
                            message, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            batch_id,
                            r.item_id,
                            r.certificate_number,
                            r.title,
                            r.original_title,
                            r.year,
                            1 if r.is_series else 0,
                            r.provider,
                            r.source_url,
                            r.source_id,
                            r.status_raw,
                            r.classification,
                            stage,
                            d1_p,
                            d2_p,
                            d3_p,
                            msg,
                            now,
                            now,
                        ),
                    )
                    if stage == "skipped":
                        skipped += 1
                    else:
                        added += 1
                except sqlite3.IntegrityError:
                    skipped += 1
            self._conn.commit()
        return added, skipped

    def create_episode_task(
        self,
        parent: TaskRecord,
        item_id: str,
        title: str,
        season: int,
        episode: int,
        episode_meta: dict[str, Any],
    ) -> Optional[TaskRecord]:
        with self._lock:
            now = self._now()
            existing = self._conn.execute("SELECT * FROM tasks WHERE item_id = ?", (item_id,)).fetchone()
            if existing:
                return self._row_to_task(existing)
            cur = self._conn.execute(
                """
                INSERT INTO tasks(
                    batch_id, item_id, certificate_number, title, original_title, year,
                    is_series, season, episode, provider, source_url, source_id,
                    status_raw, classification, stage, message, parent_task_id,
                    episode_meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    parent.batch_id,
                    item_id,
                    parent.certificate_number,
                    title,
                    parent.original_title,
                    parent.year,
                    season,
                    episode,
                    parent.provider,
                    parent.source_url,
                    parent.source_id,
                    parent.status_raw,
                    parent.classification,
                    f"Серия S{season:02d}E{episode:02d} в очереди",
                    parent.id,
                    json.dumps(episode_meta, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_task(int(cur.lastrowid))

    def get_task(self, task_id: int) -> Optional[TaskRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row) if row else None

    def get_task_by_item_id(self, item_id: str) -> Optional[TaskRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE item_id = ?", (item_id,)).fetchone()
            return self._row_to_task(row) if row else None

    def _build_task_filter(
        self,
        stage: str = "",
        search: str = "",
        provider: str = "",
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if stage and stage != "all":
            parts = [s.strip() for s in stage.split(",") if s.strip()]
            if len(parts) == 1:
                clauses.append("stage = ?")
                params.append(parts[0])
            elif parts:
                ph = ",".join("?" for _ in parts)
                clauses.append(f"stage IN ({ph})")
                params.extend(parts)
        if provider and provider != "all":
            clauses.append("provider = ?")
            params.append(provider.strip().lower())
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(item_id LIKE ? OR certificate_number LIKE ? OR title LIKE ? OR original_title LIKE ?)")
            params.extend([like, like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def count_tasks(self, stage: str = "", search: str = "", provider: str = "") -> int:
        where, params = self._build_task_filter(stage=stage, search=search, provider=provider)
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM tasks {where}", params).fetchone()
            return int(row["cnt"]) if row else 0

    def list_tasks(
        self,
        stage: str = "",
        search: str = "",
        limit: int = 500,
        offset: int = 0,
        provider: str = "",
    ) -> list[TaskRecord]:
        where, params = self._build_task_filter(stage=stage, search=search, provider=provider)
        sql = f"""
            SELECT * FROM tasks {where}
            ORDER BY
                CASE stage
                    WHEN 'downloading' THEN 0
                    WHEN 'transcoding' THEN 1
                    WHEN 'extracting' THEN 2
                    WHEN 'cleaning' THEN 3
                    WHEN 'downloaded' THEN 4
                    WHEN 'transcoded' THEN 5
                    WHEN 'queued' THEN 6
                    WHEN 'failed' THEN 7
                    WHEN 'paused' THEN 8
                    WHEN 'completed' THEN 9
                    WHEN 'skipped' THEN 10
                    ELSE 11
                END,
                id ASC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_task(r) for r in rows]

    def task_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT stage, COUNT(*) AS cnt FROM tasks GROUP BY stage").fetchall()
            counts = {r["stage"]: int(r["cnt"]) for r in rows}
            counts["total"] = sum(counts.values())
            return counts

    def find_task_for_torrent(self, topic_id: str, candidate_ids: tuple[str, ...]) -> Optional[TaskRecord]:
        """Indexed SQL lookup matching a .torrent by topic_id, item_id, or certificate_number."""
        clean_topic = (topic_id or "").strip()
        ids = tuple(dict.fromkeys(c.strip() for c in candidate_ids if c and c.strip()))
        clauses: list[str] = []
        params: list[Any] = []
        if clean_topic:
            clauses.append("source_id = ?")
            params.append(clean_topic)
        if ids:
            ph = ",".join("?" for _ in ids)
            clauses.append(f"item_id IN ({ph})")
            params.extend(ids)
            clauses.append(f"certificate_number IN ({ph})")
            params.extend(ids)
        if not clauses:
            return None
        sql = f"SELECT * FROM tasks WHERE {' OR '.join(clauses)} ORDER BY id ASC LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return self._row_to_task(row) if row else None

    def next_queued_task(
        self,
        exclude_providers: Optional[set[str]] = None,
        local_torrent_checker: Optional[Callable[[TaskRecord], bool]] = None,
    ) -> Optional[TaskRecord]:
        """Return next runnable queued task, skipping auth-blocked providers unless a local .torrent exists."""
        with self._lock:
            if not exclude_providers:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE stage = 'queued' ORDER BY id ASC LIMIT 1"
                ).fetchone()
                return self._row_to_task(row) if row else None

            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE stage = 'queued' ORDER BY id ASC"
            ).fetchall()
            for r in rows:
                task = self._row_to_task(r)
                if task.provider not in exclude_providers:
                    return task
                if task.provider == "rutracker" and local_torrent_checker is not None:
                    try:
                        if local_torrent_checker(task):
                            return task
                    except Exception:
                        pass
            return None

    def update_task(self, task_id: int, **fields: Any) -> Optional[TaskRecord]:
        allowed = {
            "stage",
            "download_progress",
            "transcode_progress",
            "stills_progress",
            "message",
            "error",
            "retries",
            "source_path",
            "disk2_path",
            "disk3_dir",
            "source_deleted",
            "was_hdr",
            "has_audio",
            "episode_meta_json",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_task(task_id)
        for bool_col in ("source_deleted", "was_hdr", "has_audio"):
            if bool_col in updates:
                updates[bool_col] = 1 if updates[bool_col] else 0
        with self._lock:
            updates["updated_at"] = self._now()
            set_sql = ", ".join(f"{k} = ?" for k in updates.keys())
            vals = list(updates.values()) + [task_id]
            self._conn.execute(f"UPDATE tasks SET {set_sql} WHERE id = ?", vals)
            self._conn.commit()
            return self.get_task(task_id)

    def add_log(self, task_id: int, message: str, level: str = "INFO") -> None:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO task_logs(task_id, level, message, created_at) VALUES (?, ?, ?, ?)",
                (task_id, level, message[:2000], self._now()),
            )
            if cur.lastrowid and int(cur.lastrowid) % 50 == 0:
                self._conn.execute(
                    """
                    DELETE FROM task_logs
                    WHERE task_id = ?
                      AND id NOT IN (
                        SELECT id FROM task_logs
                        WHERE task_id = ?
                        ORDER BY id DESC
                        LIMIT 500
                      )
                    """,
                    (task_id, task_id),
                )
            self._conn.commit()

    def get_logs(self, task_id: int, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, level, message, created_at FROM task_logs WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def retry_task(self, task_id: int) -> Optional[TaskRecord]:
        return self.update_task(
            task_id,
            stage="queued",
            error="",
            message="Повторная постановка в очередь",
            retries=0,
        )

    def retry_all_failed(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE tasks
                SET stage = 'queued', error = '', retries = 0, message = 'Повтор в очереди', updated_at = ?
                WHERE stage IN ('failed', 'paused')
                """,
                (self._now(),),
            )
            self._conn.commit()
            return cur.rowcount

    def bulk_update_tasks(self, task_ids: list[int], action: str) -> int:
        """Apply retry/skip/delete to selected non-active tasks in one transaction."""
        ids = list(dict.fromkeys(int(tid) for tid in task_ids if int(tid) > 0))
        if not ids:
            return 0
        ph_ids = ",".join("?" for _ in ids)
        ph_active = ",".join("?" for _ in _ACTIVE_STAGES)
        with self._lock:
            if action == "retry":
                cur = self._conn.execute(
                    f"""
                    UPDATE tasks
                    SET stage = 'queued', error = '', retries = 0,
                        message = 'Повтор в очереди', updated_at = ?
                    WHERE id IN ({ph_ids}) AND stage NOT IN ({ph_active})
                    """,
                    [self._now(), *ids, *_ACTIVE_STAGES],
                )
            elif action == "skip":
                cur = self._conn.execute(
                    f"""
                    UPDATE tasks
                    SET stage = 'skipped', message = 'Пропущено вручную', updated_at = ?
                    WHERE id IN ({ph_ids}) AND stage NOT IN ({ph_active})
                    """,
                    [self._now(), *ids, *_ACTIVE_STAGES],
                )
            elif action == "delete":
                cur = self._conn.execute(
                    f"""
                    DELETE FROM tasks
                    WHERE id IN ({ph_ids}) AND stage NOT IN ({ph_active})
                    """,
                    [*ids, *_ACTIVE_STAGES],
                )
            else:
                raise ValueError(f"Unsupported bulk action: {action}")
            self._conn.commit()
            return int(cur.rowcount)

    def clear_completed(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tasks WHERE stage IN ('completed', 'skipped')")
            self._conn.commit()
            return cur.rowcount

    def clear_all_tasks(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tasks")
            self._conn.commit()
            return cur.rowcount

    def claim_next_task(
        self,
        from_stage: str,
        to_stage: str,
        active_message: str = "",
    ) -> Optional[TaskRecord]:
        """Atomically claim the oldest task in `from_stage` and move it to `to_stage` across processes."""
        with self._lock:
            now = self._now()
            self._conn.commit()
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE stage = ? ORDER BY id ASC LIMIT 1",
                    (from_stage,),
                ).fetchone()
                if not row:
                    self._conn.commit()
                    return None
                task_id = int(row["id"])
                if active_message:
                    self._conn.execute(
                        "UPDATE tasks SET stage = ?, message = ?, updated_at = ? WHERE id = ?",
                        (to_stage, active_message, now, task_id),
                    )
                else:
                    self._conn.execute(
                        "UPDATE tasks SET stage = ?, updated_at = ? WHERE id = ?",
                        (to_stage, now, task_id),
                    )
                updated_row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                self._conn.commit()
                return self._row_to_task(updated_row) if updated_row else None
            except Exception:
                self._conn.rollback()
                raise

    def is_queue_enabled(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM settings_kv WHERE key = 'queue_enabled'").fetchone()
            if not row:
                return False
            try:
                return bool(json.loads(row["value_json"]))
            except Exception:
                return False

    def set_queue_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings_kv(key, value_json)
                VALUES ('queue_enabled', ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                """,
                ("true" if enabled else "false",),
            )
            self._conn.commit()

    def touch_heartbeat(self, role: str, info: Optional[dict[str, Any]] = None) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO worker_heartbeats(role, info_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(role) DO UPDATE SET info_json = excluded.info_json, updated_at = excluded.updated_at
                """,
                (role, json.dumps(info or {}, ensure_ascii=False), time.time()),
            )
            self._conn.commit()

    def get_heartbeats(self, max_age_sec: float = 15.0) -> dict[str, dict[str, Any]]:
        now = time.time()
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            rows = self._conn.execute("SELECT role, info_json, updated_at FROM worker_heartbeats").fetchall()
            for r in rows:
                age = now - float(r["updated_at"] or 0.0)
                if age <= max_age_sec:
                    try:
                        info = json.loads(r["info_json"] or "{}")
                    except ValueError:
                        info = {}
                    out[str(r["role"])] = {"online": True, "age_sec": round(age, 1), **info}
        return out

    def has_active_or_pending_work(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM tasks
                WHERE stage IN (
                    'queued', 'downloading', 'downloaded',
                    'transcoding', 'transcoded', 'extracting', 'cleaning'
                )
                LIMIT 1
                """
            ).fetchone()
            return row is not None

    def latest_task_timestamp(self) -> str:
        with self._lock:
            row = self._conn.execute("SELECT MAX(updated_at) AS ts FROM tasks").fetchone()
            ts = str(row["ts"] or "") if row else ""
            if ts and ts > self._last_ts:
                self._last_ts = ts
            return ts or self._now()

    def tasks_updated_since(self, last_updated_at: str) -> list[TaskRecord]:
        with self._lock:
            if not last_updated_at:
                rows = self._conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC LIMIT 50").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE updated_at > ? ORDER BY updated_at ASC LIMIT 200",
                    (last_updated_at,),
                ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def delete_task(self, task_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            self._conn.commit()
            return cur.rowcount > 0
