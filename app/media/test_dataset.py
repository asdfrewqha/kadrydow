"""1-click local multi-format pre-flight test dataset generator for KadroPipeline."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from app.config import BinaryResolver
from app.media.probe import probe_media
from app.models import ParsedCsvRow


def _available_encoders(resolver: BinaryResolver) -> set[str]:
    ff, _ = resolver.require_ffmpeg()
    proc = subprocess.run(
        [str(ff), "-hide_banner", "-encoders"],
        env=resolver.subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    found: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and len(parts[0]) == 6:
            found.add(parts[1])
    return found


def _three_scene_filter(width: int, height: int, fps: int, seg_d: float, extra_vf: str = "") -> str:
    tail = f",{extra_vf}" if extra_vf else ""
    return (
        f"[0:v][1:v][2:v]concat=n=3:v=1:a=0,setsar=1{tail},format=yuv420p[v]"
    )


def _run_ffmpeg(cmd: list[str], resolver: BinaryResolver, label: str) -> None:
    proc = subprocess.run(
        cmd,
        env=resolver.subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-800:]
        raise RuntimeError(f"Ошибка генерации {label}: {tail}")


def _build_specs(duration_sec: float, encoders: set[str]) -> list[dict[str, Any]]:
    seg_d = round(max(1.0, duration_sec / 3.0), 2)
    full_d = round(seg_d * 3.0, 2)
    mp3_enc = "libmp3lame" if "libmp3lame" in encoders else ("mp2" if "mp2" in encoders else "aac")
    opus_enc = "libopus" if "libopus" in encoders else "libvorbis"
    vpx_enc = "libvpx" if "libvpx" in encoders else "libvpx-vp9"

    def _scene_inputs(w: int, h: int, fps: int) -> list[str]:
        return [
            "-f", "lavfi", "-i", f"testsrc=s={w}x{h}:r={fps}:d={seg_d}",
            "-f", "lavfi", "-i", f"smptebars=s={w}x{h}:r={fps}:d={seg_d}",
            "-f", "lavfi", "-i", f"color=c=0x1e3a5f:s={w}x{h}:r={fps}:d={seg_d},drawbox=x=iw/4:y=ih/4:w=iw/2:h=ih/2:color=0xf59e0b@0.9:t=fill",
        ]

    return [
        {
            "item_id": "TEST_01_MP4_1080p_SDR",
            "title": "Тест 1: MP4 1080p SDR (эталон)",
            "ext": ".mp4",
            "description": "H.264 BT.709 SDR + AAC 48kHz Stereo (16:9)",
            "args": [
                *_scene_inputs(1920, 1080, 24),
                "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={full_d}",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v];[3:a]pan=stereo|c0=c0|c1=c0[a]",
                "-map", "[v]", "-map", "[a]",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                "-c:a", "aac", "-b:a", "96k",
            ],
        },
        {
            "item_id": "TEST_02_MKV_HDR10_RUS_ENG",
            "title": "Тест 2: MKV HDR10 + ENG/RUS дорожки",
            "ext": ".mkv",
            "description": "HDR BT.2020/PQ -> SDR BT.709 + приоритет русской дорожки",
            "args": [
                *_scene_inputs(1280, 720, 24),
                "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={full_d}",
                "-f", "lavfi", "-i", f"sine=frequency=660:sample_rate=48000:d={full_d}",
                "-filter_complex",
                "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p,setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc[v]",
                "-map", "[v]", "-map", "3:a:0", "-map", "4:a:0",
                "-metadata:s:a:0", "language=eng",
                "-metadata:s:a:1", "language=rus",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
                "-x264-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                "-c:a", "aac", "-b:a", "64k",
            ],
        },
        {
            "item_id": "TEST_03_DVD_VOB_ANAMORPHIC_16x9",
            "title": "Тест 3: DVD VOB 720x480 SAR 32:27 (16:9)",
            "ext": ".vob",
            "description": "Анаморфный DVD MPEG-2 + AC3 -> квадратные пиксели 854x480",
            "args": [
                *_scene_inputs(720, 480, 25),
                "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={full_d}",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,setsar=32/27,format=yuv420p[v]",
                "-map", "[v]", "-map", "3:a:0",
                "-c:v", "mpeg2video", "-b:v", "1500k",
                "-c:a", "ac3", "-b:a", "192k",
                "-f", "vob",
            ],
        },
        {
            "item_id": "TEST_04_TS_PAL_576i_INTERLACED",
            "title": "Тест 4: TS PAL 576i чересстрочный (4:3)",
            "ext": ".ts",
            "description": "Interlaced TFF MPEG-2 + MP2 -> деинтерлейс yadif + 640x480 / 768x576",
            "args": [
                *_scene_inputs(720, 576, 25),
                "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={full_d}",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,setsar=16/15,setfield=tff,format=yuv420p[v]",
                "-map", "[v]", "-map", "3:a:0",
                "-flags", "+ilme+ildct",
                "-c:v", "mpeg2video", "-b:v", "1800k",
                "-c:a", "mp2", "-b:a", "128k",
                "-f", "mpegts",
            ],
        },
        {
            "item_id": "TEST_05_AVI_XVID_MP3",
            "title": "Тест 5: AVI MPEG-4 + MP3 (DVDRip/TVRip)",
            "ext": ".avi",
            "description": f"Старый контейнер AVI: MPEG-4 + {mp3_enc} 44.1kHz",
            "args": [
                *_scene_inputs(640, 360, 24),
                "-f", "lavfi", "-i", f"sine=frequency=523:sample_rate=44100:d={full_d}",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]",
                "-map", "[v]", "-map", "3:a:0",
                "-c:v", "mpeg4", "-q:v", "5",
                "-c:a", mp3_enc, "-b:a", "128k",
            ],
        },
        {
            "item_id": "TEST_06_MOV_SCOPE_240_PCM",
            "title": "Тест 6: MOV CinemaScope 2.40:1 + PCM",
            "ext": ".mov",
            "description": "1920x800 (2.40:1) H.264 + pcm_s16le -> 1152x480 на Диске 2",
            "args": [
                *_scene_inputs(1920, 800, 24),
                "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={full_d}",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]",
                "-map", "[v]", "-map", "3:a:0",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-c:a", "pcm_s16le",
            ],
        },
        {
            "item_id": "TEST_07_WEBM_VP8_OPUS",
            "title": "Тест 7: WebM VP8 + Opus",
            "ext": ".webm",
            "description": f"Веб-формат WebM: {vpx_enc} + {opus_enc}",
            "args": [
                *_scene_inputs(640, 360, 24),
                "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:d={full_d}",
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]",
                "-map", "[v]", "-map", "3:a:0",
                "-c:v", vpx_enc, "-b:v", "500k", "-deadline", "realtime", "-cpu-used", "8",
                "-c:a", opus_enc, "-b:a", "64k",
            ],
        },
        {
            "item_id": "TEST_08_MP4_SILENT_4x3_BW",
            "title": "Тест 8: MP4 4:3 Ч/Б (немое кино без звука)",
            "ext": ".mp4",
            "description": "640x480 grayscale, 0 аудиодорожек (проверка без падений)",
            "args": [
                *_scene_inputs(640, 480, 24),
                "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,hue=s=0,format=yuv420p[v]",
                "-map", "[v]", "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
            ],
        },
    ]


def generate_local_test_dataset(
    disk1_dir: Path,
    resolver: BinaryResolver,
    duration_sec: float = 6.0,
) -> tuple[list[dict[str, Any]], list[ParsedCsvRow]]:
    """Generate 8 real multi-scene test files onto disk1_dir and probe exact metadata."""
    ff, _ = resolver.require_ffmpeg()
    disk1_dir = Path(disk1_dir)
    disk1_dir.mkdir(parents=True, exist_ok=True)
    dur = max(3.0, min(15.0, float(duration_sec)))
    encoders = _available_encoders(resolver)
    specs = _build_specs(dur, encoders)

    files_meta: list[dict[str, Any]] = []
    rows: list[ParsedCsvRow] = []
    for idx, spec in enumerate(specs, start=1):
        item_id = spec["item_id"]
        out_path = disk1_dir / f"{item_id}{spec['ext']}"
        cmd = [str(ff), "-hide_banner", "-nostdin", "-y", *spec["args"], str(out_path)]
        _run_ffmpeg(cmd, resolver, out_path.name)

        info = probe_media(out_path, resolver, sample_color_frames=False)
        size_bytes = out_path.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 2)
        files_meta.append(
            {
                "item_id": item_id,
                "filename": out_path.name,
                "path": str(out_path),
                "title": spec["title"],
                "description": spec["description"],
                "container_ext": spec["ext"],
                "size_bytes": size_bytes,
                "size_mb": size_mb,
                "duration_sec": round(info.duration_seconds, 2),
                "width": info.width,
                "height": info.height,
                "sar": info.sar,
                "video_codec": info.video_codec,
                "audio_codec": info.best_audio_codec or "none",
                "is_hdr": info.is_hdr,
                "is_interlaced": info.is_interlaced,
                "has_audio": info.best_audio_index is not None,
            }
        )
        rows.append(
            ParsedCsvRow(
                row_number=idx,
                certificate_number=item_id,
                item_id=item_id,
                title=spec["title"],
                provider="local",
                classification="ready_verified",
                reason=f"Локальный тестовый набор ({size_mb} МБ · {spec['ext']})",
                has_disk1_source=True,
            )
        )

    return files_meta, rows
