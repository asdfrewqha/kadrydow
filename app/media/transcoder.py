"""Disk 1 -> Disk 2 FFmpeg transcoder (480p, 8fps, H.264 yuv420p SDR, 48kHz Mono AAC)."""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from app.config import BinaryResolver
from app.media.probe import MediaInfo, build_hdr_to_sdr_vf, probe_media
from app.models import AppSettings

ProgressCb = Optional[Callable[[float, str], None]]


def _compute_square_480p_width(info: MediaInfo) -> int:
    if info.width <= 0 or info.height <= 0:
        return -2
    sar_num, sar_den = 1, 1
    sar_str = str(info.sar or "1:1").strip()
    if ":" in sar_str:
        parts = sar_str.split(":", 1)
        if parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) > 0 and int(parts[1]) > 0:
            sar_num, sar_den = int(parts[0]), int(parts[1])
    raw_w = (480.0 * info.width * sar_num) / (info.height * sar_den)
    return max(2, int(round(raw_w / 2.0)) * 2)


def build_transcode_command(
    source: Path,
    temp_out: Path,
    info: MediaInfo,
    resolver: BinaryResolver,
    settings: AppSettings,
) -> list[str]:
    ffmpeg, _ = resolver.require_ffmpeg()
    vf_parts: list[str] = []
    if info.is_interlaced:
        vf_parts.append("yadif=mode=send_frame:parity=auto:deint=interlaced")
    if info.is_hdr and settings.tonemap_hdr_to_sdr:
        vf_parts.append(build_hdr_to_sdr_vf(resolver))
    target_w = _compute_square_480p_width(info)
    vf_parts.extend(
        [
            f"scale={target_w}:480:flags=bicubic",
            "setsar=1",
            "fps=8",
            "format=yuv420p",
            "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709",
        ]
    )
    vf = ",".join(vf_parts)

    cmd = [
        str(ffmpeg),
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
        str(source),
        "-map",
        "0:v:0",
    ]

    if info.best_audio_index is not None:
        cmd.extend(["-map", f"0:a:{info.best_audio_index}"])

    cmd.extend(
        [
            "-vf",
            vf,
            "-r",
            "8",
            "-c:v",
            "libx264",
            "-profile:v",
            "main",
            "-level",
            "3.1",
            "-preset",
            "veryfast",
            "-crf",
            str(settings.video_crf),
            "-maxrate",
            str(settings.video_maxrate or "450k"),
            "-bufsize",
            str(settings.video_bufsize or "900k"),
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-x264-params",
            "colorprim=bt709:transfer=bt709:colormatrix=bt709",
            "-sn",
            "-dn",
        ]
    )

    if info.best_audio_index is not None:
        cmd.extend(
            [
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "1",
                "-b:a",
                str(settings.audio_bitrate or "64k"),
            ]
        )
    else:
        cmd.append("-an")

    cmd.extend(["-movflags", "+faststart", "-f", "mp4", str(temp_out)])
    return cmd


def transcode_to_disk2(
    source: Path,
    dest_mp4: Path,
    resolver: BinaryResolver,
    settings: AppSettings,
    progress_cb: ProgressCb = None,
    cancel_event: Optional[threading.Event] = None,
    source_info: Optional[MediaInfo] = None,
) -> MediaInfo:
    """Transcode source video (and audio if present) atomically into Disk 2 MP4."""
    source = Path(source).resolve()
    dest_mp4 = Path(dest_mp4)
    dest_mp4.parent.mkdir(parents=True, exist_ok=True)
    temp_out = dest_mp4.with_suffix(".mp4.part")
    temp_out.unlink(missing_ok=True)

    info = source_info if source_info is not None else probe_media(source, resolver, sample_color_frames=True)
    cmd = build_transcode_command(source, temp_out, info, resolver, settings)

    if progress_cb:
        hdr_note = " (HDR→SDR)" if info.is_hdr and settings.tonemap_hdr_to_sdr else ""
        aud_note = " + звук AAC 48kHz Mono" if info.best_audio_index is not None else " (без звука в исходнике)"
        progress_cb(1.0, f"Перекодирование 480p 8fps{hdr_note}{aud_note}")

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=resolver.subprocess_env(),
    )

    duration = info.duration_seconds
    proc_timeout = float(settings.processing_timeout_seconds or 2700)
    deadline = time.monotonic() + proc_timeout
    abort_reason: list[Optional[str]] = [None]
    stop_watch = threading.Event()
    stderr_lines: list[str] = []

    def _read_stderr() -> None:
        if proc.stderr:
            for line in proc.stderr:
                stderr_lines.append(line.rstrip())
                if len(stderr_lines) > 100:
                    stderr_lines.pop(0)

    def _watchdog() -> None:
        while not stop_watch.wait(0.5):
            if proc.poll() is not None:
                return
            if cancel_event and cancel_event.is_set():
                abort_reason[0] = "cancel"
            elif time.monotonic() > deadline:
                abort_reason[0] = f"Превышен таймаут перекодирования FFmpeg ({int(proc_timeout)} с)"
            if abort_reason[0]:
                try:
                    proc.terminate()
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return

    stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
    stderr_thread.start()
    watch_thread = threading.Thread(target=_watchdog, daemon=True)
    watch_thread.start()

    try:
        if proc.stdout:
            for raw in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    abort_reason[0] = "cancel"
                    proc.terminate()
                    proc.wait(timeout=10)
                    temp_out.unlink(missing_ok=True)
                    raise InterruptedError("Перекодирование остановлено пользователем")
                line = raw.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        val = float(line.split("=", 1)[1])
                        sec = val / 1_000_000.0
                        if duration > 0 and progress_cb:
                            pct = min(98.0, max(1.0, (sec / duration) * 98.0))
                            progress_cb(pct, f"Перекодирование: {pct:.0f}% ({sec:.0f}/{duration:.0f} с)")
                    except ValueError:
                        pass
                elif line == "progress=end" and progress_cb:
                    progress_cb(99.0, "Проверка результата перекодирования...")

        rc = proc.wait()
        stderr_thread.join(timeout=5)
        if abort_reason[0] == "cancel":
            temp_out.unlink(missing_ok=True)
            raise InterruptedError("Перекодирование остановлено пользователем")
        if abort_reason[0]:
            temp_out.unlink(missing_ok=True)
            raise TimeoutError(abort_reason[0])
        if rc != 0:
            temp_out.unlink(missing_ok=True)
            err = "\n".join(stderr_lines[-15:])
            raise RuntimeError(f"Ошибка FFmpeg (код {rc}): {err}")
    except BaseException:
        stop_watch.set()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        temp_out.unlink(missing_ok=True)
        raise
    finally:
        stop_watch.set()
        watch_thread.join(timeout=2)

    if not temp_out.is_file() or temp_out.stat().st_size < 1024:
        temp_out.unlink(missing_ok=True)
        raise RuntimeError("FFmpeg создал пустой или повреждённый выходной файл")

    out_info = probe_media(temp_out, resolver, sample_color_frames=False)
    if out_info.height != 480:
        temp_out.unlink(missing_ok=True)
        raise RuntimeError(f"Некорректная высота видео после перекодирования: {out_info.height}px (ожидалось 480px)")
    if out_info.duration_seconds <= 0:
        temp_out.unlink(missing_ok=True)
        raise RuntimeError("Некорректная длительность видео после перекодирования")
    if info.best_audio_index is not None:
        if out_info.best_audio_index is None:
            temp_out.unlink(missing_ok=True)
            raise RuntimeError("Аудиодорожка потерялась при перекодировании")
        if out_info.best_audio_sample_rate != 48000 or out_info.best_audio_channels != 1:
            temp_out.unlink(missing_ok=True)
            raise RuntimeError(
                f"Неверные параметры аудио: {out_info.best_audio_sample_rate}Hz / {out_info.best_audio_channels}ch"
            )

    temp_out.replace(dest_mp4)
    if progress_cb:
        mb = dest_mp4.stat().st_size / (1024 * 1024)
        progress_cb(100.0, f"Готово: {dest_mp4.name} ({mb:.1f} МБ)")
    return out_info
