"""Диск 1 -> Диск 2: запускает app/media/сжать_фильмы.py для одного фильма.

Правила обработки (MKV, H.264 CRF 26, все дорожки, кадры титров) живут только в самом скрипте.
Имя результата = имя исходника на Диске 1, то есть {Номер_ПУ} или {Номер_ПУ}_s01e01.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from app.config import BinaryResolver
from app.media.disk_state import disk2_report_path, is_disk2_ready
from app.media.probe import MediaInfo, probe_media
from app.models import AppSettings

ProgressCb = Optional[Callable[[float, str], None]]

SCRIPT = Path(__file__).with_name("сжать_фильмы.py")
# Скрипт сообщает только о начале этапа, поэтому прогресс ступенчатый
STAGES = (
    ("сжимаю", 5.0, "Сжатие видео и всех звуковых дорожек..."),
    ("снимаю кадры титров", 70.0, "Съёмка кадров титров..."),
    ("проверяю", 85.0, "Проверка сжатой копии..."),
)


def _stop(proc: subprocess.Popen) -> None:
    """Остановить скрипт вместе с запущенным им ffmpeg."""
    for sig_name in ("SIGTERM", "SIGKILL"):
        if proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                os.killpg(proc.pid, getattr(signal, sig_name))
            proc.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            continue


def transcode_to_disk2(
    source: Path,
    dest_mkv: Path,
    resolver: BinaryResolver,
    settings: AppSettings,
    progress_cb: ProgressCb = None,
    cancel_event: Optional[threading.Event] = None,
    source_info: Optional[MediaInfo] = None,
) -> MediaInfo:
    """Сжать исходник в dest_mkv (Диск2/{id}/{id}.mkv). Ошибка, если не прошла хотя бы одна проверка скрипта."""
    source, dest_mkv = Path(source).resolve(), Path(dest_mkv)
    if source.stem != dest_mkv.stem:
        raise RuntimeError(f"Имя исходника «{source.stem}» не совпадает с номером «{dest_mkv.stem}»")
    resolver.require_ffmpeg()
    disk2 = dest_mkv.parent.parent
    disk2.mkdir(parents=True, exist_ok=True)
    # Без старого отчёта скрипт сделает фильм заново, даже если исходник скачан повторно
    disk2_report_path(dest_mkv).unlink(missing_ok=True)

    timeout = float(settings.processing_timeout_seconds or 2700)
    env = {**resolver.subprocess_env(), "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), str(disk2), str(source)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=os.name != "nt",
    )
    reason: list[str] = []
    done = threading.Event()

    def _watch() -> None:
        deadline = time.monotonic() + timeout
        while not done.wait(0.5):
            if cancel_event and cancel_event.is_set():
                reason.append("cancel")
            elif time.monotonic() > deadline:
                reason.append("timeout")
            if reason:
                _stop(proc)
                return

    watcher = threading.Thread(target=_watch, daemon=True)
    watcher.start()
    lines: list[str] = []
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            lines.append(line)
            for start, pct, msg in STAGES:
                if progress_cb and line.startswith(start):
                    progress_cb(pct, msg)
        rc = proc.wait()
    finally:
        done.set()
        watcher.join(timeout=12)
        _stop(proc)
        if reason:
            (dest_mkv.parent / ".часть.mkv").unlink(missing_ok=True)

    if "cancel" in reason:
        raise InterruptedError("Сжатие остановлено пользователем")
    if "timeout" in reason:
        raise TimeoutError(f"Превышен таймаут сжатия ({int(timeout)} с)")
    if rc != 0 or not is_disk2_ready(dest_mkv):
        errors = [x.split("ОШИБКА:", 1)[1].strip() for x in lines if "ОШИБКА:" in x]
        raise RuntimeError("; ".join(errors) or "\n".join(lines[-10:]) or f"код {rc}")

    if progress_cb:
        progress_cb(100.0, f"Готово: {dest_mkv.name} ({dest_mkv.stat().st_size / 1048576:.1f} МБ)")
    return probe_media(dest_mkv, resolver, sample_color_frames=False)
