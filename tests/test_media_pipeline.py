"""Real end-to-end FFmpeg tests: Disk 1 -> Disk 2 (480p 8fps + 48kHz mono AAC + HDR->SDR) -> Disk 3 (Kadroteka) -> Disk 1 delete -> Dedup skip."""
from __future__ import annotations

import asyncio
import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.config import BinaryResolver
from app.db import PipelineDB
from app.media.probe import probe_media
from app.models import AppSettings, ParsedCsvRow
from app.security import CredentialVault
from app.worker import PipelineWorker


def _require_ffmpeg_or_skip() -> BinaryResolver:
    resolver = BinaryResolver()
    if not resolver.ffmpeg or not resolver.ffprobe:
        pytest.skip("FFmpeg/FFprobe not available")
    return resolver


def _make_multiscene_sdr_video(dest: Path, resolver: BinaryResolver) -> None:
    """Generate a 6-second 1080p video with 3 distinct color scenes and 44.1kHz stereo audio."""
    ff, _ = resolver.require_ffmpeg()
    cmd = [
        str(ff),
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=1920x1080:r=24:d=2",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=1920x1080:r=24:d=2",
        "-f",
        "lavfi",
        "-i",
        "testsrc=s=1920x1080:r=24:d=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=44100:duration=6",
        "-filter_complex",
        "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v];[3:a]pan=stereo|c0=c0|c1=c0[a]",
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        str(dest),
    ]
    subprocess.run(cmd, check=True, env=resolver.subprocess_env(), capture_output=True)


def _make_hdr_video(dest: Path, resolver: BinaryResolver) -> None:
    """Generate a 3-second HDR-tagged (BT.2020 / SMPTE2084) clip with stereo audio."""
    ff, _ = resolver.require_ffmpeg()
    cmd = [
        str(ff),
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=s=1280x720:r=24:d=3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=523:sample_rate=48000:duration=3",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt2020",
        "-color_trc",
        "smpte2084",
        "-colorspace",
        "bt2020nc",
        "-x264-params",
        "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        str(dest),
    ]
    subprocess.run(cmd, check=True, env=resolver.subprocess_env(), capture_output=True)


def test_full_three_disk_pipeline_sdr_audio_cleanup_and_dedup(tmp_path: Path):
    resolver = _require_ffmpeg_or_skip()
    d1, d2, d3 = tmp_path / "disk1", tmp_path / "disk2", tmp_path / "disk3"
    for d in (d1, d2, d3):
        d.mkdir()

    cert_id = "111009999"
    source = d1 / f"{cert_id}.mp4"
    _make_multiscene_sdr_video(source, resolver)
    assert source.is_file()

    db = PipelineDB(db_path=tmp_path / "test.db")
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    settings = AppSettings(
        disk1_path=str(d1),
        disk2_path=str(d2),
        disk3_path=str(d3),
        delete_source_after_processing=True,
        overwrite_existing=False,
        tonemap_hdr_to_sdr=True,
        assume_bt709_sdr=True,
    )
    db.save_settings(settings)

    row = ParsedCsvRow(
        row_number=2,
        certificate_number=cert_id,
        item_id=cert_id,
        title="Test Film SDR",
        provider="local",
        classification="ready_verified",
    )
    db.add_tasks_from_csv([row])
    task = db.get_task_by_item_id(cert_id)
    assert task is not None

    worker = PipelineWorker(db=db, vault=vault)
    result = asyncio.run(worker.process_single_task(task.id, settings=settings, resolver_override=resolver))

    # 1. Completed & Disk 1 source deleted immediately
    assert result.stage == "completed"
    assert result.source_deleted is True
    assert not source.exists(), "Disk 1 source file must be deleted after Disk 2 & Disk 3 succeed"

    # 2. Disk 2 video & audio strict compliance
    out_d2 = d2 / f"{cert_id}.mp4"
    assert out_d2.is_file()
    info = probe_media(out_d2, resolver, sample_color_frames=False)
    assert info.height == 480
    assert abs(info.fps - 8.0) < 0.2
    assert info.video_codec == "h264"
    assert info.pix_fmt == "yuv420p"
    assert info.best_audio_index is not None, "Audio track must be preserved!"
    assert info.best_audio_codec == "aac"
    assert info.best_audio_sample_rate == 48000
    assert info.best_audio_channels == 1

    # 3. Disk 3 exact Kadroteka structure
    out_d3 = d3 / cert_id
    job_file = out_d3 / "job.json"
    assert job_file.is_file()
    job = json.loads(job_file.read_text(encoding="utf-8"))
    assert job["status"] == "awaiting_visual_review"
    assert job["editorial_review"] == "pending"
    assert len(job["chunks"]) >= 1

    chunk_dir = out_d3 / "chunk-001"
    catalog_file = chunk_dir / "catalog.json"
    editorial_file = chunk_dir / "editorial.csv"
    assert catalog_file.is_file()
    assert editorial_file.is_file()

    catalog = json.loads(catalog_file.read_text(encoding="utf-8"))
    assert len(catalog["frames"]) >= 1
    assert len(catalog["contact_sheets"]) >= 1
    for sheet in catalog["contact_sheets"]:
        assert (chunk_dir / sheet).is_file()
    for frame in catalog["frames"]:
        fp = chunk_dir / frame["image"]
        assert fp.is_file() and fp.suffix == ".webp"

    with editorial_file.open("r", encoding="utf-8-sig") as f:
        header = next(csv.reader(f))
        assert header == [
            "id",
            "image",
            "timecode",
            "source_pts",
            "time_base",
            "selected",
            "status",
            "description_ru",
            "tags_ru",
            "flags",
        ]

    # 4. Deduplication: second run skips immediately without re-downloading or failing
    skipped = asyncio.run(worker.process_single_task(task.id, settings=settings, resolver_override=resolver))
    assert skipped.stage == "skipped"
    db.close()


def test_hdr_source_auto_tonemaps_to_sdr_without_error(tmp_path: Path):
    resolver = _require_ffmpeg_or_skip()
    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir()

    cert_id = "222008888"
    source = d1 / f"{cert_id}.mp4"
    _make_hdr_video(source, resolver)

    db = PipelineDB(db_path=tmp_path / "hdr.db")
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    settings = AppSettings(
        disk1_path=str(d1),
        disk2_path=str(d2),
        disk3_path=str(d3),
        delete_source_after_processing=True,
        tonemap_hdr_to_sdr=True,
    )
    db.save_settings(settings)
    db.add_tasks_from_csv(
        [
            ParsedCsvRow(
                row_number=2,
                certificate_number=cert_id,
                item_id=cert_id,
                title="HDR Test Film",
                provider="local",
                classification="ready_verified",
            )
        ]
    )
    task = db.get_task_by_item_id(cert_id)
    assert task is not None

    worker = PipelineWorker(db=db, vault=vault)
    result = asyncio.run(worker.process_single_task(task.id, settings=settings, resolver_override=resolver))

    assert result.stage == "completed"
    assert result.was_hdr is True
    assert not source.exists()

    out_d2 = d2 / f"{cert_id}.mp4"
    out_info = probe_media(out_d2, resolver, sample_color_frames=False)
    assert out_info.height == 480
    assert out_info.color_transfer == "bt709"
    assert out_info.best_audio_sample_rate == 48000
    assert out_info.best_audio_channels == 1

    catalog = json.loads((d3 / cert_id / "chunk-001" / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["color_pipeline"]["interpretation"] == "hdr_tonemapped_to_bt709_sdr"
    db.close()


def test_dvd_multi_vob_streaming_remux_pts_reset_and_low_space_consume(tmp_path: Path):
    from app.providers.torrent_rt import RuTrackerProvider

    resolver = _require_ffmpeg_or_skip()
    ff, _ = resolver.require_ffmpeg()
    d1, d2, d3, vob_dir = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3", tmp_path / "vobs"
    for d in (d1, d2, d3, vob_dir):
        d.mkdir()

    # Generate 3 separate 2-second MPEG-2 + AC3 VOBs, each starting at PTS 0.0s (simulates DVD PTS resets)
    vob1 = vob_dir / "VTS_04_1.VOB"
    vob2 = vob_dir / "VTS_04_2.VOB"
    vob10 = vob_dir / "VTS_04_10.VOB"
    for target, color, freq in ((vob1, "red", 440), (vob2, "blue", 554), (vob10, "green", 659)):
        cmd = [
            str(ff),
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=720x480:r=25:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:sample_rate=48000:d=2",
            "-c:v",
            "mpeg2video",
            "-b:v",
            "1500k",
            "-c:a",
            "ac3",
            "-b:a",
            "192k",
            "-f",
            "vob",
            str(target),
        ]
        subprocess.run(cmd, check=True, env=resolver.subprocess_env(), capture_output=True)

    settings = AppSettings(
        disk1_path=str(d1),
        disk2_path=str(d2),
        disk3_path=str(d3),
        delete_source_after_processing=True,
        tonemap_hdr_to_sdr=True,
    )
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    prov = RuTrackerProvider(settings, vault, resolver)

    cert_id = "333007777"
    out_mkv = prov._concat_dvd_vobs([vob10, vob2, vob1], d1 / f"{cert_id}.mkv", force_consume=True)
    assert out_mkv.name == f"{cert_id}.mkv"
    assert out_mkv.is_file() and out_mkv.stat().st_size > 100 * 1024
    # Low-space streaming consume must delete each VOB right after piping it into FFmpeg
    assert not vob1.exists() and not vob2.exists() and not vob10.exists()

    info = probe_media(out_mkv, resolver, sample_color_frames=False)
    assert info.duration_seconds >= 5.5, f"Expected ~6.0s stitched duration, got {info.duration_seconds}"
    assert info.best_audio_index is not None and info.best_audio_codec == "ac3"

    # Full end-to-end Disk 1 -> Disk 2 -> Disk 3 -> cleanup
    db = PipelineDB(db_path=tmp_path / "dvd.db")
    db.save_settings(settings)
    db.add_tasks_from_csv(
        [
            ParsedCsvRow(
                row_number=2,
                certificate_number=cert_id,
                item_id=cert_id,
                title="DVD Test Film",
                provider="local",
                classification="ready_verified",
            )
        ]
    )
    task = db.get_task_by_item_id(cert_id)
    assert task is not None
    worker = PipelineWorker(db=db, vault=vault)
    result = asyncio.run(worker.process_single_task(task.id, settings=settings, resolver_override=resolver))

    assert result.stage == "completed"
    assert not out_mkv.exists()
    out_d2 = d2 / f"{cert_id}.mp4"
    d2_info = probe_media(out_d2, resolver, sample_color_frames=False)
    assert d2_info.height == 480
    assert abs(d2_info.fps - 8.0) < 0.2
    assert d2_info.best_audio_sample_rate == 48000
    assert d2_info.best_audio_channels == 1
    assert (d3 / cert_id / "job.json").is_file()
    db.close()
