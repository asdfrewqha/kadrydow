"""Cross-platform portable installer for FFmpeg, FFprobe, aria2c, and libtorrent."""
from __future__ import annotations

import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from app.config import BIN_DIR, BinaryResolver, exe_name, has_libtorrent, is_macos, is_windows

ProgressCallback = Optional[Callable[[str, float], None]]

WINDOWS_FFMPEG_URLS = [
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
]
WINDOWS_ARIA2_URLS = [
    "https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip",
]
LINUX_BTBN_URLS = [
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
]


def _emit(cb: ProgressCallback, msg: str, pct: float) -> None:
    if cb:
        cb(msg, pct)


def _download_file(url: str, dest: Path, cb: ProgressCallback, label: str, start_pct: float = 0.0, span_pct: float = 80.0) -> None:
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
                        pct = start_pct + min(1.0, downloaded / total) * span_pct
                        mb = downloaded / (1024 * 1024)
                        tmb = total / (1024 * 1024)
                        _emit(cb, f"{label}: {mb:.1f} / {tmb:.1f} МБ", pct)


def _make_executable(path: Path) -> None:
    if not is_windows():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _clear_macos_quarantine(target_dir: Path) -> None:
    if is_macos():
        try:
            subprocess.run(["xattr", "-cr", str(target_dir)], check=False, capture_output=True, timeout=15)
        except Exception:
            pass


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


def _arch_slug() -> str:
    m = platform.machine().lower()
    if m in ("arm64", "aarch64"):
        return "arm64"
    return "amd64"


def _copy_from_static_ffmpeg(cb: ProgressCallback) -> Optional[dict[str, str]]:
    """Fallback: fetch platform binaries via `static-ffmpeg` PyPI package into ./bin/."""
    try:
        import static_ffmpeg.run as srun  # type: ignore

        _emit(cb, "Скачиваю FFmpeg через static-ffmpeg...", 25.0)
        ff_src, fp_src = srun.get_or_fetch_platform_executables_else_raise()
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        ff_dst = BIN_DIR / exe_name("ffmpeg")
        fp_dst = BIN_DIR / exe_name("ffprobe")
        shutil.copy2(ff_src, ff_dst)
        shutil.copy2(fp_src, fp_dst)
        _make_executable(ff_dst)
        _make_executable(fp_dst)
        _clear_macos_quarantine(BIN_DIR)
        _emit(cb, "FFmpeg установлен через static-ffmpeg!", 100.0)
        return {"ffmpeg": str(ff_dst), "ffprobe": str(fp_dst)}
    except Exception:
        return None


def install_portable_ffmpeg(progress_cb: ProgressCallback = None) -> dict[str, str]:
    """Download portable ffmpeg + ffprobe into ./bin/ for Windows, macOS, or Linux."""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    last_error: Optional[Exception] = None
    arch = _arch_slug()

    with tempfile.TemporaryDirectory(prefix="kadro_ffmpeg_") as tmp:
        tmp_path = Path(tmp)
        if is_windows():
            for url in WINDOWS_FFMPEG_URLS:
                try:
                    archive = tmp_path / "ffmpeg.zip"
                    _emit(progress_cb, "Скачиваю FFmpeg для Windows...", 2.0)
                    _download_file(url, archive, progress_cb, "Загрузка FFmpeg", start_pct=2.0, span_pct=65.0)
                    _emit(progress_cb, "Распаковываю ffmpeg.exe и ffprobe.exe...", 69.0)
                    found = _extract_binaries_from_zip(archive, BIN_DIR, ("ffmpeg", "ffprobe"))
                    if len(found) >= 2:
                        return {
                            "ffmpeg": str(BIN_DIR / exe_name("ffmpeg")),
                            "ffprobe": str(BIN_DIR / exe_name("ffprobe")),
                        }
                except Exception as exc:
                    last_error = exc
        elif is_macos():
            try:
                for idx, tool in enumerate(("ffmpeg", "ffprobe")):
                    url = f"https://ffmpeg.martin-riedl.de/redirect/latest/macos/{arch}/snapshot/{tool}.zip"
                    archive = tmp_path / f"{tool}.zip"
                    _emit(progress_cb, f"Скачиваю {tool} для macOS ({arch})...", 5.0 + idx * 32.0)
                    _download_file(url, archive, progress_cb, f"Загрузка {tool}", start_pct=5.0 + idx * 32.0, span_pct=30.0)
                    _extract_binaries_from_zip(archive, BIN_DIR, (tool,))
                _clear_macos_quarantine(BIN_DIR)
                if (BIN_DIR / "ffmpeg").is_file() and (BIN_DIR / "ffprobe").is_file():
                    return {
                        "ffmpeg": str(BIN_DIR / "ffmpeg"),
                        "ffprobe": str(BIN_DIR / "ffprobe"),
                    }
            except Exception as exc:
                last_error = exc
        else:
            # Linux: martin-riedl.de snapshot works for both amd64 & arm64; BtbN fallback for amd64
            try:
                for idx, tool in enumerate(("ffmpeg", "ffprobe")):
                    url = f"https://ffmpeg.martin-riedl.de/redirect/latest/linux/{arch}/snapshot/{tool}.zip"
                    archive = tmp_path / f"{tool}.zip"
                    _emit(progress_cb, f"Скачиваю {tool} для Linux ({arch})...", 5.0 + idx * 32.0)
                    _download_file(url, archive, progress_cb, f"Загрузка {tool}", start_pct=5.0 + idx * 32.0, span_pct=30.0)
                    _extract_binaries_from_zip(archive, BIN_DIR, (tool,))
                if (BIN_DIR / "ffmpeg").is_file() and (BIN_DIR / "ffprobe").is_file():
                    return {
                        "ffmpeg": str(BIN_DIR / "ffmpeg"),
                        "ffprobe": str(BIN_DIR / "ffprobe"),
                    }
            except Exception as exc:
                last_error = exc
            if arch == "amd64":
                for url in LINUX_BTBN_URLS:
                    try:
                        archive = tmp_path / "ffmpeg.tar.xz"
                        _download_file(url, archive, progress_cb, "Загрузка FFmpeg", start_pct=5.0, span_pct=60.0)
                        found = _extract_binaries_from_tar(archive, BIN_DIR, ("ffmpeg", "ffprobe"))
                        if len(found) >= 2:
                            return {
                                "ffmpeg": str(BIN_DIR / "ffmpeg"),
                                "ffprobe": str(BIN_DIR / "ffprobe"),
                            }
                    except Exception as exc:
                        last_error = exc

    fallback = _copy_from_static_ffmpeg(progress_cb)
    if fallback:
        return fallback

    raise RuntimeError(f"Не удалось автоматически установить FFmpeg: {last_error}")


def install_portable_aria2(progress_cb: ProgressCallback = None) -> Optional[str]:
    """Download portable aria2c.exe on Windows into ./bin/aria2c.exe."""
    if not is_windows():
        return None
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    target = BIN_DIR / "aria2c.exe"
    if target.is_file():
        return str(target)
    with tempfile.TemporaryDirectory(prefix="kadro_aria2_") as tmp:
        archive = Path(tmp) / "aria2.zip"
        for url in WINDOWS_ARIA2_URLS:
            try:
                _emit(progress_cb, "Скачиваю aria2c.exe для торрентов...", 75.0)
                _download_file(url, archive, progress_cb, "Загрузка aria2c", start_pct=75.0, span_pct=15.0)
                found = _extract_binaries_from_zip(archive, BIN_DIR, ("aria2c",))
                if found:
                    return str(found[0])
            except Exception:
                continue
    return None


def install_libtorrent_wheel(progress_cb: ProgressCallback = None) -> bool:
    """Install prebuilt binary wheel of libtorrent (no compiler needed)."""
    if has_libtorrent():
        return True
    try:
        _emit(progress_cb, "Устанавливаю встроенный торрент-модуль libtorrent...", 85.0)
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--only-binary=:all:", "libtorrent"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        return proc.returncode == 0
    except Exception:
        return False


def install_all_components(progress_cb: ProgressCallback = None) -> dict[str, Any]:
    """Install/verify FFmpeg, FFprobe, portable aria2c (Windows), and native libtorrent wheel."""
    resolver = BinaryResolver()
    if not (resolver.ffmpeg and resolver.ffprobe):
        install_portable_ffmpeg(progress_cb=progress_cb)
    else:
        _emit(progress_cb, "FFmpeg и FFprobe уже установлены.", 70.0)

    resolver = BinaryResolver()
    if is_windows() and not resolver.aria2c:
        install_portable_aria2(progress_cb=progress_cb)

    if not has_libtorrent():
        ok = install_libtorrent_wheel(progress_cb=progress_cb)
        if not ok and is_macos() and not resolver.aria2c and shutil.which("brew"):
            _emit(progress_cb, "Пробую установить aria2 через Homebrew...", 92.0)
            subprocess.run(["brew", "install", "aria2"], check=False, capture_output=True, timeout=300)

    _clear_macos_quarantine(BIN_DIR)
    status = BinaryResolver().status_dict()
    _emit(progress_cb, "Готово! Проверка завершена.", 100.0)
    return status


def ensure_ffmpeg(progress_cb: ProgressCallback = None) -> tuple[Path, Path]:
    resolver = BinaryResolver()
    if resolver.ffmpeg and resolver.ffprobe:
        return resolver.ffmpeg, resolver.ffprobe
    install_portable_ffmpeg(progress_cb=progress_cb)
    return BinaryResolver().require_ffmpeg()
