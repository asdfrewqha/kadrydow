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
