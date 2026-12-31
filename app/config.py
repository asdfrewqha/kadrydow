"""Cross-platform paths, filesystem browser, and media/torrent binary resolution."""
from __future__ import annotations

import importlib.util
import os
import platform
import re
import shutil
import string
import sys
from pathlib import Path
from typing import Any, Optional

from app.models import AppSettings

_HOST_DRIVE_RE = re.compile(r"^/host_drives/([a-zA-Z])(?:/(.*))?$")
_WIN_DRIVE_RE = re.compile(r"^([a-zA-Z]):(?:[\\/](.*))?$")

APP_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = APP_ROOT / "data"
BIN_DIR = APP_ROOT / "bin"
LOGS_DIR = APP_ROOT / "logs"
TMP_DIR = APP_ROOT / "tmp"
STATIC_DIR = APP_ROOT / "static"
PRESETS_CSV_DIR = APP_ROOT / "presets" / "csv"
USER_CSV_DIR = DATA_DIR / "csv_library"
TORRENTS_DIR = DATA_DIR / "torrents"
DB_PATH = DATA_DIR / "pipeline.db"


def get_db_path() -> Path:
    """Return active SQLite DB path, honoring KADRO_DB_PATH override (e.g. pytest isolation)."""
    override = (os.environ.get("KADRO_DB_PATH") or "").strip()
    return Path(override) if override else DB_PATH

for _d in (DATA_DIR, BIN_DIR, LOGS_DIR, TMP_DIR, USER_CSV_DIR, TORRENTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def exe_name(name: str) -> str:
    return f"{name}.exe" if is_windows() and not name.lower().endswith(".exe") else name


def has_libtorrent() -> bool:
    return importlib.util.find_spec("libtorrent") is not None


def default_disk_paths() -> tuple[str, str, str]:
    base = DATA_DIR / "storage"
    return (
        os.environ.get("KADRO_DEFAULT_DISK1") or str(base / "disk1_sources"),
        os.environ.get("KADRO_DEFAULT_DISK2") or str(base / "disk2_transcoded"),
        os.environ.get("KADRO_DEFAULT_DISK3") or "",  # Диск 3 необязателен: без него стиллы не нарезаются
    )


def normalize_runtime_path(path_str: str) -> str:
    """Normalize disk paths between native Windows (E:\\d1) and Docker Desktop (/host_drives/e/d1)."""
    raw = (path_str or "").strip()
    if not raw:
        return ""
    if is_windows():
        m = _HOST_DRIVE_RE.match(raw.replace("\\", "/"))
        if m:
            letter = m.group(1).upper()
            rest = (m.group(2) or "").replace("/", "\\").strip("\\")
            return f"{letter}:\\{rest}" if rest else f"{letter}:\\"
        return raw
    m = _WIN_DRIVE_RE.match(raw)
    if m:
        letter = m.group(1).lower()
        mount_root = Path(f"/host_drives/{letter}")
        if mount_root.is_dir():
            rest = (m.group(2) or "").replace("\\", "/").strip("/")
            return f"/host_drives/{letter}/{rest}" if rest else f"/host_drives/{letter}"
    return raw


def get_disk_usage(path_str: str) -> dict[str, Any]:
    path_str = normalize_runtime_path(path_str)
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
    """List mounted drives / volume roots cleanly across Windows, macOS, Linux, and Docker."""
    roots: list[tuple[str, Path]] = []
    in_docker = os.environ.get("KADRO_DOCKER") == "1"

    def _is_root_symlink(path: Path) -> bool:
        try:
            return path.is_symlink() and str(path.resolve()) == "/"
        except OSError:
            return False

    host_drives = Path("/host_drives")
    if not is_windows() and host_drives.is_dir():
        try:
            for child in sorted(host_drives.iterdir()):
                if child.is_dir():
                    if len(child.name) == 1 and child.name.isalpha():
                        roots.append((f"Диск {child.name.upper()}:", child))
                    else:
                        roots.append((child.name, child))
        except OSError:
            pass

    if is_windows():
        for letter in string.ascii_uppercase:
            drive = Path(f"{letter}:\\")
            if drive.exists():
                roots.append((f"Диск {letter}:", drive))
    elif in_docker:
        # macOS Docker Desktop / OrbStack user homes (/Users/<name>)
        users_dir = Path("/Users")
        if users_dir.is_dir():
            try:
                for child in sorted(users_dir.iterdir()):
                    if child.is_dir() and not child.name.startswith(".") and child.name != "Shared":
                        roots.append((f"Mac: {child.name}", child))
            except OSError:
                pass
        # macOS external volumes (/Volumes/*), filtering out Macintosh HD -> / symlink
        volumes = Path("/Volumes")
        if volumes.is_dir():
            try:
                for item in sorted(volumes.iterdir()):
                    if item.is_dir() and not _is_root_symlink(item):
                        roots.append((item.name, item))
            except OSError:
                pass
        # Linux host mounts (/mnt, /media, /run/media)
        for base in (Path("/mnt"), Path("/media"), Path("/run/media")):
            if base.is_dir():
                try:
                    for child in sorted(base.iterdir()):
                        if child.is_dir():
                            roots.append((child.name, child))
                except OSError:
                    pass
        # Always expose project's bind-mounted ./data directory
        roots.append(("Папка проекта (data)", DATA_DIR))
    elif is_macos():
        volumes = Path("/Volumes")
        if volumes.is_dir():
            for item in sorted(volumes.iterdir()):
                if item.is_dir() and not _is_root_symlink(item):
                    roots.append((item.name, item))
        home = Path.home()
        roots.append((home.name or str(home), home))
        roots.append((APP_ROOT.name or str(APP_ROOT), APP_ROOT))
    else:
        volumes = Path("/Volumes")
        if volumes.is_dir():
            try:
                for item in sorted(volumes.iterdir()):
                    if item.is_dir() and not _is_root_symlink(item):
                        roots.append((item.name, item))
            except OSError:
                pass
        for base in (Path("/mnt"), Path("/media"), Path("/run/media")):
            if base.is_dir():
                try:
                    for child in sorted(base.iterdir()):
                        if child.is_dir():
                            roots.append((child.name, child))
                except OSError:
                    pass
        home = Path.home()
        roots.append((home.name or str(home), home))
        roots.append((APP_ROOT.name or str(APP_ROOT), APP_ROOT))

    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for display_name, root in roots:
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        usage = get_disk_usage(key)
        result.append(
            {
                "name": display_name or root.name or key,
                "path": key,
                "free_gb": usage["free_gb"],
                "total_gb": usage["total_gb"],
                "used_percent": usage["used_percent"],
            }
        )
    return result


def browse_directory(path_str: str = "") -> dict[str, Any]:
    """Browse directories for the GUI disk/folder picker."""
    path_str = normalize_runtime_path(path_str)
    if not path_str:
        roots = list_system_roots()
        return {"current": "", "parent": "", "entries": roots, "roots": roots}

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


def _static_ffmpeg_paths() -> tuple[Optional[Path], Optional[Path]]:
    """Optional fallback to the `static-ffmpeg` Python package if already downloaded."""
    if importlib.util.find_spec("static_ffmpeg") is None:
        return None, None
    try:
        import static_ffmpeg.run as srun  # type: ignore

        ff, fp = srun.get_or_fetch_platform_executables_else_raise()
        return Path(ff), Path(fp)
    except Exception:
        return None, None


class BinaryResolver:
    """Resolves ffmpeg, ffprobe, and aria2c across bundled ./bin, system PATH, and static_ffmpeg."""

    def __init__(self, settings: Optional[AppSettings] = None):
        self.settings = settings or AppSettings()

    def _candidate_paths(self, name: str) -> list[Path]:
        candidates: list[Path] = []
        binary = exe_name(name)

        explicit = getattr(self.settings, f"{name}_path", "") or ""
        if explicit.strip():
            ep = Path(explicit.strip()).expanduser()
            candidates.append(ep / binary if ep.is_dir() else ep)

        # 1. Bundled portable binaries inside ./bin/
        candidates.append(BIN_DIR / binary)

        # 2. System PATH
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

        # 3. Common platform-specific installation directories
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
                for match in winget_pkgs.glob(f"*aria2*/**/{binary}"):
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

    def resolve(self, name: str, allow_static_fetch: bool = False) -> Optional[Path]:
        for path in self._candidate_paths(name):
            try:
                if path.is_file():
                    return path.resolve()
            except OSError:
                continue
        if allow_static_fetch and name in ("ffmpeg", "ffprobe"):
            ff, fp = _static_ffmpeg_paths()
            chosen = ff if name == "ffmpeg" else fp
            if chosen and chosen.is_file():
                return chosen.resolve()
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
                "FFmpeg/FFprobe не найдены. Нажмите «Установить компоненты» в шапке или запустите установщик."
            )
        return ff, fp

    def subprocess_env(self) -> dict[str, str]:
        """Return environment with binary parent dirs prepended."""
        env = os.environ.copy()
        extra_paths: list[str] = []
        for tool in (self.ffmpeg, self.ffprobe, self.aria2c):
            if tool:
                pdir = str(tool.parent)
                if pdir not in extra_paths:
                    extra_paths.append(pdir)
        if extra_paths:
            env["PATH"] = os.pathsep.join(extra_paths) + os.pathsep + env.get("PATH", "")
        env["PYTHONUTF8"] = "1"
        return env

    def status_dict(self) -> dict[str, Any]:
        ff = self.ffmpeg
        fp = self.ffprobe
        a2 = self.aria2c
        lt_ok = has_libtorrent()
        return {
            "ffmpeg": str(ff) if ff else "",
            "ffprobe": str(fp) if fp else "",
            "aria2c": str(a2) if a2 else "",
            "ffmpeg_ok": bool(ff and fp),
            "aria2c_ok": bool(a2),
            "libtorrent_ok": lt_ok,
            "torrent_ready": bool(a2 or lt_ok),
            "all_ready": bool(ff and fp and (a2 or lt_ok)),
            "platform": sys.platform,
            "machine": platform.machine(),
        }
