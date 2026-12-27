"""Cross-platform paths, filesystem browser, and media binary resolution."""
from __future__ import annotations

import os
import platform
import shutil
import string
import sys
from pathlib import Path
from typing import Any, Optional

from app.models import AppSettings

APP_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = APP_ROOT.parent
DATA_DIR = APP_ROOT / "data"
BIN_DIR = APP_ROOT / "bin"
LOGS_DIR = APP_ROOT / "logs"
TMP_DIR = APP_ROOT / "tmp"
STATIC_DIR = APP_ROOT / "static"
DB_PATH = DATA_DIR / "pipeline.db"

for _d in (DATA_DIR, BIN_DIR, LOGS_DIR, TMP_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_macos_arm64() -> bool:
    return is_macos() and platform.machine().lower() in ("arm64", "aarch64")


def exe_name(name: str) -> str:
    return f"{name}.exe" if is_windows() and not name.lower().endswith(".exe") else name


def default_disk_paths() -> tuple[str, str, str]:
    base = DATA_DIR / "storage"
    return (
        str(base / "disk1_sources"),
        str(base / "disk2_transcoded"),
        str(base / "disk3_stills"),
    )


def get_disk_usage(path_str: str) -> dict[str, Any]:
    if not path_str:
        return {"path": "", "exists": False, "free_gb": 0.0, "total_gb": 0.0, "used_percent": 0.0}
    p = Path(path_str).expanduser()
    probe = p
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        total_gb = round(usage.total / (1024**3), 1)
        free_gb = round(usage.free / (1024**3), 1)
        used_pct = round(((usage.total - usage.free) / usage.total) * 100, 1) if usage.total else 0.0
        return {
            "path": str(p),
            "exists": p.exists(),
            "writable": os.access(probe, os.W_OK),
            "free_gb": free_gb,
            "total_gb": total_gb,
            "used_percent": used_pct,
        }
    except OSError as exc:
        return {
            "path": str(p),
            "exists": p.exists(),
            "writable": False,
            "free_gb": 0.0,
            "total_gb": 0.0,
            "used_percent": 0.0,
            "error": str(exc),
        }


def list_system_roots() -> list[dict[str, Any]]:
    """List mounted drives / volume roots cleanly across Windows, macOS, and Linux."""
    roots: list[Path] = []
    if is_windows():
        for letter in string.ascii_uppercase:
            drive = Path(f"{letter}:\\")
            if drive.exists():
                roots.append(drive)
    elif is_macos():
        volumes = Path("/Volumes")
        if volumes.is_dir():
            for item in sorted(volumes.iterdir()):
                if item.is_dir():
                    roots.append(item)
        home = Path.home()
        if home not in roots:
            roots.append(home)
        roots.append(WORKSPACE_ROOT)
    else:
        for base in (Path("/mnt"), Path("/media"), Path("/run/media")):
            if base.is_dir():
                for child in sorted(base.iterdir()):
                    if child.is_dir():
                        roots.append(child)
        roots.append(Path.home())
        roots.append(WORKSPACE_ROOT)

    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        usage = get_disk_usage(key)
        result.append(
            {
                "name": root.name or key,
                "path": key,
                "free_gb": usage["free_gb"],
                "total_gb": usage["total_gb"],
                "used_percent": usage["used_percent"],
            }
        )
    return result


def browse_directory(path_str: str = "") -> dict[str, Any]:
    """Browse directories for the GUI disk/folder picker."""
    if not path_str:
        return {"current": "", "parent": "", "entries": list_system_roots(), "roots": list_system_roots()}

    target = Path(path_str).expanduser()
    if not target.exists() or not target.is_dir():
        raise ValueError(f"Папка не найдена: {target}")
    resolved = target.resolve()

    entries: list[dict[str, Any]] = []
    try:
        children = sorted(
            (c for c in resolved.iterdir() if c.is_dir() and not c.name.startswith("$")),
            key=lambda p: p.name.lower(),
        )
        for child in children[:250]:
            entries.append({"name": child.name, "path": str(child)})
    except PermissionError:
        pass

    parent = str(resolved.parent) if resolved.parent != resolved else ""
    usage = get_disk_usage(str(resolved))
    return {
        "current": str(resolved),
        "parent": parent,
        "free_gb": usage["free_gb"],
        "total_gb": usage["total_gb"],
        "entries": entries,
        "roots": list_system_roots(),
    }


def sanitize_filename(raw: str, max_len: int = 120) -> str:
    """Make a safe cross-platform filename component (keeping letters/digits/dash/underscore)."""
    import re

    cleaned = str(raw or "").strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = cleaned.strip(". _")
    if not cleaned:
        cleaned = "item"
    return cleaned[:max_len]


class BinaryResolver:
    """Resolves ffmpeg, ffprobe, and aria2c across bundled, sibling Kadroteka, and system paths."""

    def __init__(self, settings: Optional[AppSettings] = None):
        self.settings = settings or AppSettings()

    def _candidate_paths(self, name: str) -> list[Path]:
        candidates: list[Path] = []
        binary = exe_name(name)

        explicit = getattr(self.settings, f"{name}_path", "") or ""
        if explicit.strip():
            ep = Path(explicit.strip()).expanduser()
            candidates.append(ep / binary if ep.is_dir() else ep)

        # 1. Bundled portable binaries inside kadro_pipeline/bin/
        candidates.append(BIN_DIR / binary)

        # 2. Sibling Kadroteka runtime media (macOS arm64)
        if is_macos_arm64() and name in ("ffmpeg", "ffprobe"):
            candidates.append(WORKSPACE_ROOT / "Kadroteka" / "Runtime" / "media" / name)

        # 3. System PATH
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

        # 4. Common platform-specific installation directories
        if is_windows():
            local_app = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
            candidates.extend(
                [
                    local_app / "Microsoft" / "WinGet" / "Links" / binary,
                    Path("C:/ffmpeg/bin") / binary,
                    Path("C:/Program Files/ffmpeg/bin") / binary,
                ]
            )
            winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
            if winget_pkgs.is_dir():
                for match in winget_pkgs.glob(f"*FFmpeg*/**/bin/{binary}"):
                    candidates.append(match)
        elif is_macos():
            candidates.extend(
                [
                    Path("/opt/homebrew/bin") / name,
                    Path("/usr/local/bin") / name,
                ]
            )
        else:
            candidates.extend(
                [
                    Path("/usr/bin") / name,
                    Path("/usr/local/bin") / name,
                    Path("/snap/bin") / name,
                ]
            )
        return candidates

    def resolve(self, name: str) -> Optional[Path]:
        for path in self._candidate_paths(name):
            try:
                if path.is_file():
                    return path.resolve()
            except OSError:
                continue
        return None

    @property
    def ffmpeg(self) -> Optional[Path]:
        return self.resolve("ffmpeg")

    @property
    def ffprobe(self) -> Optional[Path]:
        return self.resolve("ffprobe")

    @property
    def aria2c(self) -> Optional[Path]:
        return self.resolve("aria2c")

    def require_ffmpeg(self) -> tuple[Path, Path]:
        ff = self.ffmpeg
        fp = self.ffprobe
        if not ff or not fp:
            raise RuntimeError(
                "FFmpeg/FFprobe не найдены. Нажмите «Установить FFmpeg» в шапке или укажите путь в настройках."
            )
        return ff, fp

    def subprocess_env(self) -> dict[str, str]:
        """Return environment with binary parent dirs and macOS dylib paths prepended."""
        env = os.environ.copy()
        extra_paths: list[str] = []
        for tool in (self.ffmpeg, self.ffprobe, self.aria2c):
            if tool:
                pdir = str(tool.parent)
                if pdir not in extra_paths:
                    extra_paths.append(pdir)
        if extra_paths:
            env["PATH"] = os.pathsep.join(extra_paths) + os.pathsep + env.get("PATH", "")
            if is_macos():
                env["DYLD_LIBRARY_PATH"] = (
                    os.pathsep.join(extra_paths) + os.pathsep + env.get("DYLD_LIBRARY_PATH", "")
                )
        env["PYTHONUTF8"] = "1"
        return env

    def status_dict(self) -> dict[str, Any]:
        ff = self.ffmpeg
        fp = self.ffprobe
        a2 = self.aria2c
        return {
            "ffmpeg": str(ff) if ff else "",
            "ffprobe": str(fp) if fp else "",
            "aria2c": str(a2) if a2 else "",
            "ffmpeg_ok": bool(ff and fp),
            "aria2c_ok": bool(a2),
            "platform": sys.platform,
            "machine": platform.machine(),
        }
