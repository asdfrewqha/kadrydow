"""Требования к сжатию: дорожки, субтитры, главы, размеры, именование серий, отмена."""
import asyncio
import json
import subprocess
import threading
import time

import pytest

from app.config import BinaryResolver
from app.db import PipelineDB
from app.media.disk_state import check_item_disk_state, disk2_video_path, is_disk2_ready
from app.media.transcoder import transcode_to_disk2
from app.models import AppSettings, ParsedCsvRow
from app.security import CredentialVault
from app.worker import PipelineWorker


@pytest.fixture
def resolver():
    r = BinaryResolver(AppSettings())
    if not r.ffmpeg or not r.ffprobe:
        pytest.skip("нет ffmpeg")
    return r


def _probe(r, path):
    out = subprocess.run(
        [str(r.ffprobe), "-v", "error", "-show_streams", "-show_chapters", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


def _source(r, folder, name, size="1920x1080", seconds=8):
    """MP4: 2 звуковые дорожки, субтитры mov_text, 2 главы."""
    srt, meta, out = folder / "in.txt", folder / "meta.txt", folder / f"{name}.mp4"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nПривет\n", encoding="utf-8")
    meta.write_text(
        ";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=4\ntitle=A\n[CHAPTER]\nTIMEBASE=1/1\nSTART=4\nEND=8\ntitle=B\n",
        encoding="utf-8",
    )
    subprocess.run(
        [str(r.ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s={size}:r=24:d={seconds}",
         "-f", "lavfi", "-i", f"sine=440:d={seconds}", "-f", "lavfi", "-i", f"sine=880:d={seconds}",
         "-f", "srt", "-i", str(srt), "-f", "ffmetadata", "-i", str(meta),
         "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s", "-map_chapters", "4",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2",
         "-c:s", "mov_text", str(out)],
        check=True,
    )
    return out


def test_requirements_and_episode_naming(tmp_path, resolver):
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    item = "111009999_s01e02"
    src = _source(resolver, d1, item)
    (d1 / f"{item}.rus.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nТест\n", encoding="utf-8")
    dest = disk2_video_path(d2, item)
    transcode_to_disk2(src, dest, resolver, AppSettings())

    assert dest == d2 / item / f"{item}.mkv" and is_disk2_ready(dest)
    data = _probe(resolver, dest)
    by = lambda k: [s for s in data["streams"] if s["codec_type"] == k]
    video = by("video")[0]
    assert (video["codec_name"], video["width"], video["height"]) == ("h264", 854, 480)
    assert video["avg_frame_rate"] == "24/1"
    assert [(a["codec_name"], a["channels"], a["sample_rate"]) for a in by("audio")] == [("aac", 1, "48000")] * 2
    assert [s["codec_name"] for s in by("subtitle")] == ["subrip"]
    assert len(data["chapters"]) == 2
    assert (d2 / item / "Дорожки" / f"{item}.rus.srt").is_file()
    frames = d2 / "Кадры_титров" / item
    assert len(list((frames / "open").glob("*.jpg"))) == 8
    assert len(list((frames / "full").glob("*.jpg"))) == 8
    assert src.is_file()


def test_small_video_is_not_upscaled(tmp_path, resolver):
    src = _source(resolver, tmp_path, "small", size="640x360")
    dest = disk2_video_path(tmp_path / "d2", "small")
    assert transcode_to_disk2(src, dest, resolver, AppSettings()).width == 640


def test_unfinished_copy_is_not_ready(tmp_path):
    dest = disk2_video_path(tmp_path, "1")
    dest.parent.mkdir()
    dest.write_bytes(b"0" * 4096)
    assert not is_disk2_ready(dest)
    (dest.parent / "проверка.json").write_text('{"готово": false}', encoding="utf-8")
    assert not is_disk2_ready(dest)


def test_cancel_stops_ffmpeg_and_cleans_part_file(tmp_path, resolver):
    src = _source(resolver, tmp_path, "long", seconds=240)
    dest = disk2_video_path(tmp_path / "d2", "long")
    cancel = threading.Event()
    threading.Timer(1.5, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(InterruptedError):
        transcode_to_disk2(src, dest, resolver, AppSettings(), cancel_event=cancel)
    assert time.monotonic() - started < 10
    assert not is_disk2_ready(dest) and not (dest.parent / ".часть.mkv").exists()
    assert src.is_file()


@pytest.mark.parametrize("disk3, source_kept", [("", False), ("/Volumes/НетТакогоДиска/stills", True)])
def test_without_disk3_no_stills(tmp_path, resolver, disk3, source_kept):
    """Диск 3 не выбран: без стиллов. Выбран, но отключён: без стиллов, исходник сохраняется."""
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    src = _source(resolver, d1, "111")
    db = PipelineDB(db_path=tmp_path / "t.db")
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    cfg = AppSettings(disk1_path=str(d1), disk2_path=str(d2), disk3_path=disk3)
    db.save_settings(cfg)
    db.add_tasks_from_csv([ParsedCsvRow(row_number=2, certificate_number="111", item_id="111", title="T",
                                        provider="local", classification="ready_verified")])
    worker = PipelineWorker(db=db, vault=vault)
    task = db.get_task_by_item_id("111")
    res = asyncio.run(worker.process_single_task(task.id, settings=cfg, resolver_override=resolver))
    assert res.stage == "completed" and "без стиллов" in res.message and res.disk3_dir == ""
    assert is_disk2_ready(disk2_video_path(d2, "111"))
    assert src.exists() is source_kept
    assert not list(tmp_path.rglob("*.webp"))
    again = asyncio.run(worker.process_single_task(task.id, settings=cfg, resolver_override=resolver))
    assert again.stage == "skipped" and src.exists() is source_kept
    assert check_item_disk_state("111", cfg)["completed"] is (disk3 == "")
    db.close()
