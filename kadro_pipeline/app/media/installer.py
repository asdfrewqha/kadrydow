"""Portable FFmpeg/FFprobe installer into kadro_pipeline/bin/."""
from __future__ import annotations

import os
import platform
import shutil
import stat
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Optional

import httpx

from app.config import BIN_DIR, BinaryResolver, exe_name, is_macos, is_windows

ProgressCallback = Optional[Callable[[str, float], None]]

WINDOWS_FFMPEG_URLS = [
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
]
LINUX_FFMPEG_URLS = [
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
]
MACOS_EVERMEET_URLS = {
    "ffmpeg": "https://evermeet.cx/ffmpeg/getrelease/zip",
    "ffprobe": "https://evermeet.cx/ffmpeg/getrelease/ffprobe/zip",
}


def _emit(cb: ProgressCallback, msg: str, pct: float) -> None:
    if cb:
        cb(msg, pct)


def _download_file(url: str, dest: Path, cb: ProgressCallback, label: str) -> None:
    with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0), trust_env=True) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            downloaded = 0
            with dest.open("wb") as handle:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    handle.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        pct = min(90.0, (downloaded / total) * 85.0)
                        mb = downloaded / (1024 * 1024)
                        tmb = total / (1024 * 1024)
                        _emit(cb, f"{label}: {mb:.1f} / {tmb:.1f} МБ", pct)


def _make_executable(path: Path) -> None:
    if not is_windows():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _extract_binaries_from_zip(archive: Path, target_dir: Path, names: tuple[str, ...]) -> list[Path]:
    extracted: list[Path] = []
    wanted = {exe_name(n).lower(): exe_name(n) for n in names}
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            base = Path(info.filename).name.lower()
            if base in wanted and not info.is_dir():
                out = target_dir / wanted[base]
                with zf.open(info) as src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                _make_executable(out)
                extracted.append(out)
    return extracted


def _extract_binaries_from_tar(archive: Path, target_dir: Path, names: tuple[str, ...]) -> list[Path]:
    extracted: list[Path] = []
    wanted = {n.lower(): n for n in names}
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            base = Path(member.name).name.lower()
            if base in wanted:
                src = tf.extractfile(member)
                if src is None:
                    continue
                out = target_dir / wanted[base]
                with src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                _make_executable(out)
                extracted.append(out)
    return extracted


def install_portable_ffmpeg(progress_cb: ProgressCallback = None) -> dict[str, str]:
    """Download portable ffmpeg + ffprobe into kadro_pipeline/bin/."""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    last_error: Optional[Exception] = None

    with tempfile.TemporaryDirectory(prefix="kadro_ffmpeg_") as tmp:
        tmp_path = Path(tmp)
        if is_windows():
            for url in WINDOWS_FFMPEG_URLS:
                try:
                    archive = tmp_path / "ffmpeg.zip"
                    _emit(progress_cb, "Скачиваю FFmpeg для Windows...", 2.0)
                    _download_file(url, archive, progress_cb, "Загрузка FFmpeg")
                    _emit(progress_cb, "Распаковываю ffmpeg.exe и ffprobe.exe...", 92.0)
                    found = _extract_binaries_from_zip(archive, BIN_DIR, ("ffmpeg", "ffprobe"))
                    if len(found) >= 2:
                        _emit(progress_cb, "FFmpeg установлен!", 100.0)
                        return {
                            "ffmpeg": str(BIN_DIR / exe_name("ffmpeg")),
                            "ffprobe": str(BIN_DIR / exe_name("ffprobe")),
                        }
                except Exception as exc:
                    last_error = exc
        elif is_macos():
            machine = platform.machine().lower()
            try:
                for tool in ("ffmpeg", "ffprobe"):
                    archive = tmp_path / f"{tool}.zip"
                    _emit(progress_cb, f"Скачиваю {tool} для macOS...", 10.0 if tool == "ffmpeg" else 55.0)
                    _download_file(MACOS_EVERMEET_URLS[tool], archive, progress_cb, f"Загрузка {tool}")
                    _extract_binaries_from_zip(archive, BIN_DIR, (tool,))
                _emit(progress_cb, "FFmpeg установлен!", 100.0)
                return {
                    "ffmpeg": str(BIN_DIR / "ffmpeg"),
                    "ffprobe": str(BIN_DIR / "ffprobe"),
                }
            except Exception as exc:
                last_error = exc
                raise RuntimeError(
                    f"Не удалось скачать FFmpeg для macOS ({machine}). "
                    "Установите через Homebrew: brew install ffmpeg"
                ) from exc
        else:
            for url in LINUX_FFMPEG_URLS:
                try:
                    archive = tmp_path / "ffmpeg.tar.xz"
                    _emit(progress_cb, "Скачиваю FFmpeg для Linux...", 2.0)
                    _download_file(url, archive, progress_cb, "Загрузка FFmpeg")
                    _emit(progress_cb, "Распаковываю ffmpeg и ffprobe...", 92.0)
                    found = _extract_binaries_from_tar(archive, BIN_DIR, ("ffmpeg", "ffprobe"))
                    if len(found) >= 2:
                        _emit(progress_cb, "FFmpeg установлен!", 100.0)
                        return {
                            "ffmpeg": str(BIN_DIR / "ffmpeg"),
                            "ffprobe": str(BIN_DIR / "ffprobe"),
                        }
                except Exception as exc:
                    last_error = exc

    raise RuntimeError(f"Не удалось автоматически установить FFmpeg: {last_error}")


def ensure_ffmpeg(progress_cb: ProgressCallback = None) -> tuple[Path, Path]:
    resolver = BinaryResolver()
    if resolver.ffmpeg and resolver.ffprobe:
        return resolver.ffmpeg, resolver.ffprobe
    install_portable_ffmpeg(progress_cb=progress_cb)
    resolver = BinaryResolver()
    return resolver.require_ffmpeg()
