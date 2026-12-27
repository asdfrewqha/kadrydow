"""CLI bootstrap installer: `python -m app.bootstrap`."""
from __future__ import annotations

import sys

from app.config import BinaryResolver
from app.media.installer import install_all_components


def main() -> int:
    print("=== KadroPipeline: автоматическая установка компонентов ===", flush=True)

    last_msg = ""

    def _progress(msg: str, pct: float) -> None:
        nonlocal last_msg
        if msg != last_msg:
            print(f"[{pct:5.1f}%] {msg}", flush=True)
            last_msg = msg

    try:
        status = install_all_components(progress_cb=_progress)
    except Exception as exc:
        print(f"ОШИБКА установки компонентов: {exc}", file=sys.stderr, flush=True)
        return 1

    print("", flush=True)
    print(f"  FFmpeg     : {'OK (' + status['ffmpeg'] + ')' if status['ffmpeg_ok'] else 'НЕ НАЙДЕН'}", flush=True)
    print(f"  FFprobe    : {'OK (' + status['ffprobe'] + ')' if status['ffmpeg_ok'] else 'НЕ НАЙДЕН'}", flush=True)
    print(f"  aria2c     : {'OK (' + status['aria2c'] + ')' if status['aria2c_ok'] else 'нет (не обязателен при libtorrent)'}", flush=True)
    print(f"  libtorrent : {'OK (встроенный Python-движок)' if status['libtorrent_ok'] else 'нет'}", flush=True)
    if not status["ffmpeg_ok"]:
        return 1
    if not status["torrent_ready"]:
        print("  Предупреждение: ни aria2c, ни libtorrent не установлены (HTTP/HLS/Kinopub будут работать).", flush=True)
    print("Готово! Все основные компоненты установлены.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
