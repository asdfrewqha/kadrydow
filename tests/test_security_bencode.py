"""Tests for CredentialVault (Fernet encryption & cookies) and pure-Python bencode .torrent inspector."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.models import AppSettings, TaskRecord
from app.providers.bencode import bdecode, inspect_torrent_files
from app.providers.torrent_rt import RuTrackerProvider
from app.security import CredentialVault, cookies_netscape_to_dict, normalize_cookie_input


def _bencode(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode()
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode() + obj
    if isinstance(obj, str):
        b = obj.encode("utf-8")
        return f"{len(b)}:".encode() + b
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(
            ((k.encode("utf-8") if isinstance(k, str) else k, v) for k, v in obj.items()),
            key=lambda kv: kv[0],
        )
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


def test_credential_vault_fernet_roundtrip_and_cookie_formats(tmp_path: Path):
    vault = CredentialVault(vault_dir=tmp_path, force_file_fallback=True)
    assert vault.backend_name == "fernet_file"

    header_ck = normalize_cookie_input("Cookie: bb_session=abc123; theme=dark", default_domain="rutracker.org")
    assert "bb_session\tabc123" in header_ck
    parsed = cookies_netscape_to_dict(header_ck, "rutracker.org")
    assert parsed == {"bb_session": "abc123", "theme": "dark"}

    json_ck = normalize_cookie_input(
        '[{"domain": ".kino.watch", "path": "/", "secure": true, "expirationDate": 1999999999, "name": "sid", "value": "xyz"}]'
    )
    assert "sid\txyz" in json_ck

    vault.set("rutracker", {"username": "tester", "password": "secret", "cookies_netscape": header_ck})
    raw_enc = (tmp_path / "vault.enc").read_bytes()
    assert b"secret" not in raw_enc  # Must be encrypted on disk

    loaded = vault.get("rutracker")
    assert loaded["username"] == "tester"
    assert loaded["password"] == "secret"

    summary = vault.summary("rutracker")
    assert summary["configured"] is True
    assert summary["cookie_count"] == 2
    assert "password" not in summary

    temp_ck = vault.export_cookies_tempfile("rutracker")
    assert temp_ck is not None and temp_ck.is_file()
    try:
        assert "bb_session" in temp_ck.read_text(encoding="utf-8")
    finally:
        temp_ck.unlink(missing_ok=True)


def test_bencode_movie_series_dvd_and_mp3_rejection():
    # 1. Single movie torrent
    movie_t = _bencode({b"info": {b"name": b"Movie.1968.mkv", b"length": 1_500_000_000}})
    info = inspect_torrent_files(movie_t)
    assert info["has_video"] is True
    assert info["is_series"] is False
    assert info["is_dvd"] is False

    # 2. Multi-episode series torrent
    series_t = _bencode(
        {
            b"info": {
                b"name": b"Show.S01",
                b"files": [
                    {b"length": 400_000_000, b"path": [b"Show.S01E01.mkv"]},
                    {b"length": 410_000_000, b"path": [b"Show.S01E02.mkv"]},
                    {b"length": 1000, b"path": [b"readme.txt"]},
                ],
            }
        }
    )
    s_info = inspect_torrent_files(series_t)
    assert s_info["has_video"] is True
    assert s_info["is_series"] is True
    assert [(v.season, v.episode) for v in s_info["regular_videos"]] == [(1, 1), (1, 2)]

    # 3. DVD VIDEO_TS torrent (menu VTS_01_0.VOB ignored, VTS_01_1 & 2 kept)
    dvd_t = _bencode(
        {
            b"info": {
                b"name": b"DVD_RELEASE",
                b"files": [
                    {b"length": 10_000_000, b"path": [b"VIDEO_TS", b"VTS_01_0.VOB"]},
                    {b"length": 1_000_000_000, b"path": [b"VIDEO_TS", b"VTS_01_1.VOB"]},
                    {b"length": 900_000_000, b"path": [b"VIDEO_TS", b"VTS_01_2.VOB"]},
                ],
            }
        }
    )
    d_info = inspect_torrent_files(dvd_t)
    assert d_info["has_video"] is True
    assert d_info["is_dvd"] is True
    assert [v.index for v in d_info["dvd_main_group"]] == [2, 3]

    # 4. MP3-only album torrent rejected
    mp3_t = _bencode(
        {
            b"info": {
                b"name": b"Soundtrack MP3",
                b"files": [
                    {b"length": 5_000_000, b"path": [b"01_track.mp3"]},
                    {b"length": 6_000_000, b"path": [b"02_track.mp3"]},
                ],
            }
        }
    )
    m_info = inspect_torrent_files(mp3_t)
    assert m_info["has_video"] is False
    assert m_info["audio_only_count"] == 2


def test_standalone_torrent_resolve_and_dvd_vob_fallbacks(tmp_path: Path, monkeypatch):
    # 1. Standalone non-RuTracker .torrent (no numeric topic_id) resolves from Disk 1 / torrents dir
    d1 = tmp_path / "disk1"
    d1.mkdir()
    standalone_t = _bencode({b"info": {b"name": b"MyMovie.1970.mkv", b"length": 900_000_000}})
    (d1 / "MyCustomFilm.torrent").write_bytes(standalone_t)

    settings = AppSettings(disk1_path=str(d1), disk2_path=str(tmp_path / "d2"), disk3_path=str(tmp_path / "d3"))
    vault = CredentialVault(vault_dir=tmp_path / "vault", force_file_fallback=True)
    fake_resolver = SimpleNamespace(
        require_ffmpeg=lambda: (Path("ffmpeg"), Path("ffprobe")),
        subprocess_env=lambda: {},
    )
    prov = RuTrackerProvider(settings, vault, fake_resolver)
    task = TaskRecord(
        id=1,
        certificate_number="MyCustomFilm",
        item_id="MyCustomFilm",
        title="MyCustomFilm",
        provider="rutracker",
        source_id="MyCustomFilm",
        source_url="",
    )
    resolved = asyncio.run(prov.resolve(task))
    assert len(resolved) == 1
    assert resolved[0].item_id == "MyCustomFilm"
    assert resolved[0].torrent_bytes == standalone_t

    # 2. _concat_dvd_vobs natural sorting & fallback chain (MKV fails -> MPEG-PS succeeds; both fail -> raw VOB concat)
    vob2 = tmp_path / "VTS_04_2.VOB"
    vob10 = tmp_path / "VTS_04_10.VOB"
    vob1 = tmp_path / "VTS_04_1.VOB"
    vob1.write_bytes(b"AAA")
    vob2.write_bytes(b"BBB")
    vob10.write_bytes(b"CCC")
    out_mkv = tmp_path / "charade.mkv"

    seen_cmds: list[list[str]] = []

    def fake_run_mpg_ok(cmd, capture_output=True, env=None, timeout=1800):
        seen_cmds.append(cmd)
        out_path = Path(cmd[-1])
        if out_path.name.endswith(".mpg.part"):
            out_path.write_bytes(b"M" * 2048)
            return SimpleNamespace(returncode=0, stderr=b"")
        return SimpleNamespace(returncode=1, stderr=b"mkv copy failed")

    import app.providers.torrent_rt as rt_mod

    monkeypatch.setattr(rt_mod.subprocess, "run", fake_run_mpg_ok)
    res_mpg = prov._concat_dvd_vobs([vob10, vob2, vob1], out_mkv)
    assert res_mpg.suffix == ".mpg"
    assert res_mpg.is_file()
    # Natural sort order VTS_04_1 -> VTS_04_2 -> VTS_04_10 in concat: arg and -fflags +genpts present
    idx_i = seen_cmds[0].index("-i")
    assert seen_cmds[0][seen_cmds[0].index("-fflags") + 1] == "+genpts"
    assert seen_cmds[0][idx_i + 1].endswith("VTS_04_1.VOB|" + str(vob2) + "|" + str(vob10))
    assert "0:a?" in seen_cmds[0]

    # When both ffmpeg attempts fail, byte-contiguous .vob concat succeeds in natural order
    def fake_run_all_fail(cmd, capture_output=True, env=None, timeout=1800):
        return SimpleNamespace(returncode=1, stderr=b"ffmpeg failed")

    monkeypatch.setattr(rt_mod.subprocess, "run", fake_run_all_fail)
    res_vob = prov._concat_dvd_vobs([vob10, vob2, vob1], out_mkv)
    assert res_vob.suffix == ".vob"
    assert res_vob.read_bytes() == b"AAABBBCCC"
