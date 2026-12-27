"""Tests for CredentialVault (Fernet encryption & cookies) and pure-Python bencode .torrent inspector."""
from __future__ import annotations

import sys
from pathlib import Path

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.providers.bencode import bdecode, inspect_torrent_files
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
