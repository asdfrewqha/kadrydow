"""Comprehensive cinema format matrix, framing/SAR/deinterlace fidelity, Kinogo/Kinopub, and Docker tests."""
from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.media.disk_state import disk2_video_path
from app.config import BinaryResolver
from app.db import PipelineDB
from app.media.probe import probe_media
from app.models import AppSettings, ParsedCsvRow, TaskRecord
from app.providers.kinopub import DEFAULT_CLIENT_SECRET, KinopubProvider
from app.providers.torrent_rt import RuTrackerProvider
from app.providers.web_hls import WebHlsProvider, extract_direct_stream_from_html
from app.security import CredentialVault
from app.worker import PipelineWorker


def _require_ffmpeg_or_skip() -> BinaryResolver:
    resolver = BinaryResolver()
    if not resolver.ffmpeg or not resolver.ffprobe:
        pytest.skip("FFmpeg/FFprobe not available")
    return resolver


def _gen(cmd: list[str], resolver: BinaryResolver) -> None:
    proc = subprocess.run(cmd, env=resolver.subprocess_env(), capture_output=True)
    if proc.returncode != 0:
        pytest.fail(f"Fixture generation failed:\n{' '.join(cmd)}\n{proc.stderr.decode(errors='replace')[-1000:]}")


@pytest.mark.parametrize(
    "case_id,ext,ff_args,expect_audio,d2_size,d3_size",
    [
        (
            "dvd_16_9_anamorphic",
            ".vob",
            [
                "-f", "lavfi", "-i", "testsrc=s=720x480:r=25:d=1.5",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=1.5",
                "-vf", "setsar=32/27",
                "-c:v", "mpeg2video", "-b:v", "1500k",
                "-c:a", "ac3", "-b:a", "192k",
                "-f", "vob",
            ],
            True,
            (852, 480),
            (854, 480),
        ),
        (
            "pal_576i_interlaced_ts",
            ".ts",
            [
                "-f", "lavfi", "-i", "testsrc=s=720x576:r=25:d=1.5",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=1.5",
                "-vf", "setsar=16/15,setfield=tff",
                "-flags", "+ilme+ildct",
                "-c:v", "mpeg2video", "-b:v", "1800k",
                "-c:a", "mp2", "-b:a", "128k",
                "-f", "mpegts",
            ],
            True,
            (768, 576),
            (768, 576),
        ),
        (
            "legacy_avi_mpeg4_mp3",
            ".avi",
            [
                "-f", "lavfi", "-i", "testsrc=s=640x360:r=24:d=1.5",
                "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=44100:d=1.5",
                "-c:v", "mpeg4", "-q:v", "5",
                "-c:a", "libmp3lame", "-b:a", "128k",
            ],
            True,
            (640, 360),
            (640, 360),
        ),
        (
            "cinemascope_mov_pcm",
            ".mov",
            [
                "-f", "lavfi", "-i", "testsrc=s=1920x800:r=24:d=1.5",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=1.5",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "pcm_s16le",
            ],
            True,
            (854, 356),
            (1920, 800),
        ),
        (
            "webm_vp8_opus",
            ".webm",
            [
                "-f", "lavfi", "-i", "testsrc=s=640x360:r=24:d=1.5",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=1.5",
                "-c:v", "libvpx", "-b:v", "500k", "-deadline", "realtime", "-cpu-used", "8",
                "-c:a", "libopus", "-b:a", "64k",
            ],
            True,
            (640, 360),
            (640, 360),
        ),
        (
            "wmv_wmv2_wmav2",
            ".wmv",
            [
                "-f", "lavfi", "-i", "testsrc=s=640x480:r=24:d=1.5",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:d=1.5",
                "-c:v", "wmv2", "-b:v", "800k",
                "-c:a", "wmav2", "-b:a", "96k",
            ],
            True,
            (640, 480),
            (640, 480),
        ),
        (
            "silent_archival_4_3_mp4",
            ".mp4",
            [
                "-f", "lavfi", "-i", "testsrc=s=640x480:r=24:d=1.5",
                "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            ],
            False,
            (640, 480),
            (640, 480),
        ),
    ],
)
def test_cinema_format_matrix_end_to_end(
    tmp_path: Path,
    case_id: str,
    ext: str,
    ff_args: list[str],
    expect_audio: bool,
    d2_size: tuple[int, int],
    d3_size: tuple[int, int],
):
    resolver = _require_ffmpeg_or_skip()
    ff, _ = resolver.require_ffmpeg()
    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir()

    item_id = f"FMT_{case_id}"
    src = d1 / f"{item_id}{ext}"
    _gen([str(ff), "-hide_banner", "-y", *ff_args, str(src)], resolver)
    assert src.is_file() and src.stat().st_size > 1024

    src_info = probe_media(src, resolver, sample_color_frames=False)

    settings = AppSettings(
        disk1_path=str(d1),
        disk2_path=str(d2),
        disk3_path=str(d3),
        delete_source_after_processing=True,
        assume_bt709_sdr=True,
        tonemap_hdr_to_sdr=True,
    )
    db = PipelineDB(db_path=tmp_path / "fmt.db")
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    db.save_settings(settings)
    db.add_tasks_from_csv(
        [
            ParsedCsvRow(
                row_number=2,
                certificate_number=item_id,
                item_id=item_id,
                title=case_id,
                provider="local",
                classification="ready_verified",
            )
        ]
    )
    task = db.get_task_by_item_id(item_id)
    assert task is not None
    res = asyncio.run(PipelineWorker(db=db, vault=vault).process_single_task(task.id, settings=settings, resolver_override=resolver))
    assert res.stage == "completed", f"{case_id} failed: {res.error}"
    assert not src.exists(), f"{case_id} Disk 1 source was not deleted"

    # Disk 2 verification (ширина до 854 без увеличения, квадратный пиксель, звук)
    out_d2 = disk2_video_path(d2, item_id)
    d2_info = probe_media(out_d2, resolver, sample_color_frames=False)
    assert (d2_info.width, d2_info.height) == d2_size, f"{case_id} Disk 2 size {(d2_info.width, d2_info.height)} != {d2_size}"
    assert d2_info.sar in ("1:1", "0:1", "")
    assert abs(d2_info.fps - src_info.fps) < 0.5, "Частота кадров должна остаться родной"
    if expect_audio:
        assert d2_info.best_audio_index is not None
        assert d2_info.best_audio_codec == "aac"
        assert d2_info.best_audio_sample_rate == 48000
        assert d2_info.best_audio_channels == 1
    else:
        assert res.has_audio is False
        assert d2_info.best_audio_index is None

    # Disk 3 verification (flat square-pixel stills geometry)
    webps = list((d3 / item_id).glob("*.webp"))
    assert len(webps) >= 1, f"{case_id} produced no stills"
    with Image.open(webps[0]) as im:
        assert im.size == d3_size, f"{case_id} Disk 3 WebP size {im.size} != {d3_size}"
    db.close()


def test_dvd_4_3_intro_then_16_9_feature_preserves_16_9_framing(tmp_path: Path):
    resolver = _require_ffmpeg_or_skip()
    ff, _ = resolver.require_ffmpeg()
    vob_dir, d1, d2, d3 = tmp_path / "vobs", tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (vob_dir, d1, d2, d3):
        d.mkdir()

    # VTS_01_1.VOB: 4:3 color bars intro; VTS_01_2.VOB & VTS_01_3.VOB: 16:9 feature
    v1 = vob_dir / "VTS_01_1.VOB"
    v2 = vob_dir / "VTS_01_2.VOB"
    v3 = vob_dir / "VTS_01_3.VOB"
    _gen(
        [str(ff), "-hide_banner", "-y", "-f", "lavfi", "-i", "smptebars=s=720x480:r=25:d=1.0",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=1.0",
         "-vf", "setsar=8/9", "-c:v", "mpeg2video", "-b:v", "1500k", "-c:a", "ac3", "-b:a", "192k", "-f", "vob", str(v1)],
        resolver,
    )
    for target, color in ((v2, "blue"), (v3, "green")):
        _gen(
            [str(ff), "-hide_banner", "-y", "-f", "lavfi", "-i", f"color=c={color}:s=720x480:r=25:d=1.5",
             "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=48000:d=1.5",
             "-vf", "setsar=32/27", "-c:v", "mpeg2video", "-b:v", "1500k", "-c:a", "ac3", "-b:a", "192k", "-f", "vob", str(target)],
            resolver,
        )

    settings = AppSettings(disk1_path=str(d1), disk2_path=str(d2), disk3_path=str(d3), delete_source_after_processing=True)
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    prov = RuTrackerProvider(settings, vault, resolver)
    assert prov._detect_dvd_feature_dar([v1, v2, v3]) == "16:9"

    out_mkv = prov._concat_dvd_vobs([v1, v2, v3], d1 / "DVD_INTRO_MIX.mkv", force_consume=True)
    assert out_mkv.is_file()

    db = PipelineDB(db_path=tmp_path / "mix.db")
    db.save_settings(settings)
    db.add_tasks_from_csv(
        [ParsedCsvRow(row_number=2, certificate_number="DVD_INTRO_MIX", item_id="DVD_INTRO_MIX", title="Mix DVD", provider="local", classification="ready_verified")]
    )
    task = db.get_task_by_item_id("DVD_INTRO_MIX")
    assert task is not None
    res = asyncio.run(PipelineWorker(db=db, vault=vault).process_single_task(task.id, settings=settings, resolver_override=resolver))
    assert res.stage == "completed"
    webps = list((d3 / "DVD_INTRO_MIX").glob("*.webp"))
    assert webps
    with Image.open(webps[0]) as im:
        assert im.size == (854, 480)
    db.close()


def test_multitrack_russian_audio_preference_and_only_sharpest_stills(tmp_path: Path):
    resolver = _require_ffmpeg_or_skip()
    ff, _ = resolver.require_ffmpeg()
    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir()

    src = d1 / "RUS_MULTI.mkv"
    _gen(
        [
            str(ff), "-hide_banner", "-y",
            "-f", "lavfi", "-i", "testsrc=s=1280x720:r=24:d=2.0",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=2.0",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:d=2.0",
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
            "-metadata:s:a:0", "language=eng",
            "-metadata:s:a:1", "language=rus",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k",
            str(src),
        ],
        resolver,
    )

    info = probe_media(src, resolver, sample_color_frames=False)
    assert info.best_audio_index == 1  # Russian track preferred over English track 0

    settings = AppSettings(
        disk1_path=str(d1),
        disk2_path=str(d2),
        disk3_path=str(d3),
        stills_only_sharpest=True,
        delete_source_after_processing=True,
    )
    db = PipelineDB(db_path=tmp_path / "rus.db")
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    db.save_settings(settings)
    db.add_tasks_from_csv(
        [ParsedCsvRow(row_number=2, certificate_number="RUS_MULTI", item_id="RUS_MULTI", title="Rus", provider="local", classification="ready_verified")]
    )
    task = db.get_task_by_item_id("RUS_MULTI")
    assert task is not None
    res = asyncio.run(PipelineWorker(db=db, vault=vault).process_single_task(task.id, settings=settings, resolver_override=resolver))
    assert res.stage == "completed"
    cat = json.loads((d3 / "RUS_MULTI" / "catalog.json").read_text(encoding="utf-8"))
    webps = list((d3 / "RUS_MULTI").glob("*.webp"))
    assert len(cat["frames"]) == len(webps) == 1
    assert cat["frames"][0]["selected_by_sharpness"] is True
    db.close()


def test_kinogo_two_hop_extractor_and_local_hls_ffmpeg_download(tmp_path: Path):
    resolver = _require_ffmpeg_or_skip()
    ff, _ = resolver.require_ffmpeg()

    # 1. Extract helper prefers direct master.m3u8 over x-px?m= wrapper and PlayerJS 1080p SDR over 2160p HDR
    wrapped_html = (
        '<script>var cfg = {'
        'download: "https://dl.showvid.ws/x-px?m=https%3A%2F%2Fcdn.example.com%2Fvideo%2Fmaster.m3u8%3Ft%3D1",'
        'hls: "https://cdn.example.com/video/master.m3u8?t=1"'
        '};</script>'
    )
    assert extract_direct_stream_from_html(wrapped_html, "https://embed.example.com") == "https://cdn.example.com/video/master.m3u8?t=1"

    pj_html = 'file: "[2160p HDR]https://cdn.example.com/4k_hdr.m3u8,[1080p]https://cdn.example.com/1080.m3u8,[720p]https://cdn.example.com/720.m3u8"'
    assert extract_direct_stream_from_html(pj_html, "https://embed.example.com", prefer_sdr=True) == "https://cdn.example.com/1080.m3u8"

    # 2. Spin up local HTTP HLS server (real FFmpeg-generated video+audio master.m3u8)
    hls_dir = tmp_path / "hls"
    hls_dir.mkdir()
    _gen(
        [
            str(ff), "-hide_banner", "-y",
            "-f", "lavfi", "-i", "testsrc=s=640x360:r=24:d=2.0",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=2.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k",
            "-hls_time", "1", "-hls_list_size", "0",
            "-f", "hls", str(hls_dir / "master.m3u8"),
        ],
        resolver,
    )

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(hls_dir))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()
    try:
        m3u8_url = f"http://127.0.0.1:{port}/master.m3u8"
        settings = AppSettings(disk1_path=str(tmp_path / "d1"))
        vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
        prov = WebHlsProvider(settings, vault, resolver)

        orig_client = httpx.Client

        def mock_kinogo(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if u == "https://mov.kinogo1.biz/123-film-2026-kinogo.html":
                return httpx.Response(
                    200,
                    text=(
                        '<a class="short-title" href="https://mov.kinogo1.biz/123-film-2026-kinogo/trailer-kinogo">Трейлер</a>'
                        '<a class="short-title" href="https://mov.kinogo1.biz/123-film-2026-kinogo/kinogo-usa">Плеер США</a>'
                        '<iframe src="https://balabolka.stravers.live/?kp=123"></iframe>'
                    ),
                )
            if u.endswith("/kinogo-usa"):
                return httpx.Response(200, text='<iframe src="https://api1646.delivembd.ws/embed/kp/123"></iframe>')
            if "balabolka.stravers.live" in u:
                return httpx.Response(200, text="<html><body>js-only</body></html>")
            if "delivembd.ws" in u:
                return httpx.Response(
                    200,
                    text=f'download: "https://dl.showvid.ws/x-px?m=fake", src: "{m3u8_url}"',
                )
            return httpx.Response(404)

        with patch(
            "app.providers.web_hls.httpx.Client",
            side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(mock_kinogo), **kw),
        ):
            media_url, hdrs = prov._extract_html_media_url("https://mov.kinogo1.biz/123-film-2026-kinogo.html", "kinogo")
        assert media_url == m3u8_url
        assert "delivembd.ws" in hdrs.get("Referer", "")

        out_mp4 = prov._download_hls_with_ffmpeg(media_url, tmp_path / "d1" / "kinogo_test.mp4", hdrs, None, None)
        assert out_mp4.is_file()
        mp4_info = probe_media(out_mp4, resolver, sample_color_frames=False)
        assert mp4_info.width == 640 and mp4_info.height == 360
        assert mp4_info.best_audio_index is not None
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_kinopub_secret_refresh_sdr_pick_and_series_expansion(tmp_path: Path):
    assert DEFAULT_CLIENT_SECRET == "cgg3gtifu46urtfp2zp1nqtba0k2ezxh"
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    vault.set("kinopub", {"api_token": "expired_tok", "refresh_token": "ref_tok"})
    cfg = AppSettings(prefer_sdr=True)
    prov = KinopubProvider(cfg, vault, BinaryResolver(cfg))
    orig_client = httpx.AsyncClient
    calls: list[str] = []

    def mock_kp(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "/oauth2/token" in str(request.url):
            assert f"client_secret={DEFAULT_CLIENT_SECRET}" in request.content.decode()
            return httpx.Response(200, json={"access_token": "fresh_tok", "refresh_token": "new_ref"})
        if "/v1/items/100981" in str(request.url):
            if request.headers.get("Authorization") == "Bearer expired_tok":
                return httpx.Response(401, json={"error": "expired"})
            return httpx.Response(
                200,
                json={
                    "item": {
                        "id": 100981,
                        "seasons": [
                            {
                                "number": 1,
                                "episodes": [
                                    {
                                        "number": 1,
                                        "files": [
                                            {"quality": "2160p HDR10", "h": 2160, "url": {"http": "https://cdn/hdr.mp4"}},
                                            {"quality": "1080p", "h": 1080, "url": {"http": "https://cdn/s01e01_1080.mp4"}},
                                        ],
                                    },
                                    {
                                        "number": 2,
                                        "files": [
                                            {"quality": "720p", "h": 720, "url": {"hls4": "https://cdn/s01e02.m3u8"}},
                                        ],
                                    },
                                ],
                            }
                        ],
                    }
                },
            )
        return httpx.Response(404)

    task = TaskRecord(
        id=1,
        certificate_number="211010324",
        item_id="211010324",
        title="Горький-53",
        provider="kinopub",
        source_url="https://kino.watch/item/view/100981",
        source_id="",
        is_series=True,
    )
    with patch(
        "app.providers.kinopub.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(mock_kp), **kw),
    ):
        items = asyncio.run(prov.resolve(task))

    assert len(items) == 2
    assert items[0].item_id == "211010324_s01e01"
    assert items[0].download_url == "https://cdn/s01e01_1080.mp4"  # SDR 1080p preferred over 4K HDR10
    assert items[0].is_hls is False
    assert items[1].item_id == "211010324_s01e02"
    assert items[1].download_url == "https://cdn/s01e02.m3u8"
    assert items[1].is_hls is True
    assert vault.get("kinopub")["api_token"] == "fresh_tok"


def test_resolve_hls_master_streams_prefers_sdr_1080p_and_russian_audio():
    from app.providers.web_hls import resolve_hls_master_streams

    master_m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio0",NAME="ukr0",DEFAULT=YES,LANGUAGE="uk",URI="index-a-uk.m3u8"',
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio0",NAME="eng1",DEFAULT=NO,LANGUAGE="en",URI="index-a-en.m3u8"',
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio0",NAME="rus2",DEFAULT=NO,LANGUAGE="ru",URI="index-a-ru.m3u8"',
            '#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=640x360,CODECS="avc1.4d401e",AUDIO="audio0"',
            "v360.m3u8",
            '#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.64001f",AUDIO="audio0"',
            "v720.m3u8",
            '#EXT-X-STREAM-INF:BANDWIDTH=12000000,RESOLUTION=3840x2160,CODECS="hev1.2.4.L150",AUDIO="audio0"',
            "v2160_hdr.m3u8",
        ]
    )
    orig_client = httpx.Client

    def mock_hls(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=master_m3u8)

    with patch(
        "app.providers.web_hls.httpx.Client",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(mock_hls), **kw),
    ):
        v_url, a_url = resolve_hls_master_streams("https://cdn.example.com/hls/master.m3u8", prefer_sdr=True)

    assert v_url == "https://cdn.example.com/hls/v720.m3u8"
    assert a_url == "https://cdn.example.com/hls/index-a-ru.m3u8"


def test_docker_compose_files_launchers_and_path_mapping(tmp_path: Path, monkeypatch):
    if os.environ.get("KADRO_DOCKER") != "1":
        for rel in (
            "Dockerfile",
            "docker-compose.yml",
            "docker-compose.windows.yml",
            "docker-compose.mac.yml",
            "docker-compose.linux.yml",
            ".dockerignore",
            ".env.example",
            "Start_Docker_Windows.bat",
            "start_docker_mac_linux.sh",
        ):
            assert (PIPELINE_ROOT / rel).is_file(), f"Missing {rel}"

    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd.exe", "/c", "Start_Docker_Windows.bat", "--check"],
            cwd=str(PIPELINE_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        assert proc.returncode == 0
        assert "CHECK_OK:" in (proc.stdout or "")

    if shutil.which("docker"):
        for args in (
            ["docker", "compose", "config", "--quiet"],
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.windows.yml", "config", "--quiet"],
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.mac.yml", "config", "--quiet"],
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.linux.yml", "config", "--quiet"],
        ):
            dproc = subprocess.run(args, cwd=str(PIPELINE_ROOT), capture_output=True, text=True, timeout=15)
            assert dproc.returncode == 0, f"{args}: {dproc.stderr}"

    # Verify bi-directional /host_drives/<letter> normalization and root discovery
    import app.config as cfg_mod

    orig_is_dir = Path.is_dir
    orig_iterdir = Path.iterdir
    fake_drives = [Path("/host_drives/c"), Path("/host_drives/e")]

    def fake_is_dir(self: Path) -> bool:
        s = str(self).replace("\\", "/")
        if s in ("/host_drives", "/host_drives/c", "/host_drives/e", "/host_drives/d"):
            return True
        if s.startswith("/disks/disk"):
            return False
        return orig_is_dir(self)

    def fake_iterdir(self: Path):
        if str(self).replace("\\", "/") == "/host_drives":
            return iter(fake_drives)
        return orig_iterdir(self)

    # POSIX Docker mode: E:\d1 -> /host_drives/e/d1
    monkeypatch.setattr(cfg_mod, "is_windows", lambda: False)
    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    monkeypatch.setattr(cfg_mod, "get_disk_usage", lambda p: {"path": p, "exists": True, "free_gb": 50.0, "total_gb": 100.0, "used_percent": 50.0})

    db = PipelineDB(db_path=tmp_path / "dock.db")
    db.save_settings(AppSettings(disk1_path="E:\\d1", disk2_path="E:\\d2", disk3_path="E:\\d3"))
    mapped = db.get_settings()
    assert mapped.disk1_path == "/host_drives/e/d1"
    assert mapped.disk2_path == "/host_drives/e/d2"
    assert mapped.disk3_path == "/host_drives/e/d3"

    # Legacy nonexistent /disks/disk1 resets cleanly to default instead of staying stuck
    db.save_settings(AppSettings(disk1_path="/disks/disk1", disk2_path="/disks/disk2", disk3_path="/disks/disk3"))
    recovered = db.get_settings()
    assert recovered.disk1_path != "/disks/disk1"

    roots = cfg_mod.list_system_roots()
    root_names = [r["name"] for r in roots]
    assert "Диск C:" in root_names
    assert "Диск E:" in root_names
    assert not any("/disks/disk" in r["path"] for r in roots)

    # Native Windows mode: /host_drives/e/d1 -> E:\d1
    monkeypatch.setattr(cfg_mod, "is_windows", lambda: True)
    assert cfg_mod.normalize_runtime_path("/host_drives/e/d1") == "E:\\d1"
    assert cfg_mod.normalize_runtime_path("/host_drives/c") == "C:\\"
    db.close()
