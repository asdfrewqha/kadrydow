"""Tests for CSV auto-parser, validator, non-video filtering, and dedup flags."""
from __future__ import annotations

import json
import sys
from pathlib import Path

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
PRESETS_CSV_DIR = PIPELINE_ROOT / "presets" / "csv"
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.csv_parser import parse_csv_bytes, parse_csv_file
from app.models import AppSettings


def test_real_kinopub_csv():
    path = PRESETS_CSV_DIR / "2_Сериалы_kinopub.csv"
    assert path.is_file(), f"Missing built-in CSV: {path}"
    preview, rows = parse_csv_file(path)
    assert preview.detected_schema == "kinopub"
    assert preview.delimiter == ";"
    assert preview.total_rows == 8053
    assert preview.counts["actionable"] == 36
    assert all(r.provider == "kinopub" for r in rows if r.classification in ("ready_verified", "ready_needs_check"))
    assert any(r.is_series for r in rows if r.classification in ("ready_verified", "ready_needs_check"))


def test_real_rutracker_csv_filters_mp3_album():
    path = PRESETS_CSV_DIR / "3_Общественное_достояние_США_rutracker_results_1.csv"
    assert path.is_file(), f"Missing built-in CSV: {path}"
    preview, rows = parse_csv_file(path)
    assert preview.detected_schema == "rutracker"
    assert preview.total_rows == 162
    us021 = next(r for r in rows if r.certificate_number == "US021")
    assert us021.classification == "skipped_non_video"
    assert "аудио" in us021.reason.lower()
    assert preview.counts["skipped_non_video"] == 6
    assert preview.counts["actionable"] == 108


def test_real_kinogo_csv_ignores_kinopoisk_metadata_urls():
    path = PRESETS_CSV_DIR / "kinogo-results (1).csv"
    assert path.is_file(), f"Missing built-in CSV: {path}"
    preview, rows = parse_csv_file(path)
    assert preview.detected_schema == "kinogo"
    assert preview.total_rows == 24613
    assert preview.counts["actionable"] == 394
    for r in rows:
        if r.classification in ("ready_verified", "ready_needs_check"):
            assert "kinopoisk.ru" not in r.source_url.lower()
            assert r.provider == "kinogo"


def test_csv_cp1251_and_dedup_detection(tmp_path: Path):
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d3 = tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir()
    # Create completed item 1110001
    (d2 / "1110001").mkdir()
    (d2 / "1110001" / "1110001.mkv").write_bytes(b"\x00" * 2048)
    (d2 / "1110001" / "проверка.json").write_text('{"готово": true}', encoding="utf-8")
    (d3 / "1110001").mkdir()
    (d3 / "1110001" / "job.json").write_text(json.dumps({"status": "awaiting_visual_review"}), encoding="utf-8")
    # Create disk1-only item 1110002
    (d1 / "1110002.mkv").write_bytes(b"\x00" * 2048)

    csv_text = (
        "Номер ПУ,Название,Ссылка,Статус\n"
        "1110001,Готовый фильм,https://example.com/1,найден\n"
        "1110002,С исходником,https://example.com/2,найден\n"
        ",Без ПУ,https://example.com/3,найден\n"
    ).encode("cp1251")

    settings = AppSettings(disk1_path=str(d1), disk2_path=str(d2), disk3_path=str(d3))
    preview, rows = parse_csv_bytes(csv_text, filename="test.csv", settings=settings)
    assert preview.encoding == "cp1251"
    assert preview.delimiter == ","
    assert preview.counts["already_completed"] == 1
    assert preview.counts["has_disk1_source"] == 1
    assert preview.counts["invalid"] == 1
    assert rows[0].already_completed is True
    assert rows[1].has_disk1_source is True
    assert rows[2].classification == "invalid"


def test_csv_bare_cr_and_rejects_binary_or_torrent():
    import pytest

    # Bare CR line endings normalized cleanly without _csv.Error
    bare_cr = "Номер ПУ;Название;Ссылка;Статус\r12345;Тест;https://example.com/v;найден\r"
    prev, rows = parse_csv_bytes(bare_cr.encode("utf-8"), filename="cr.csv")
    assert prev.total_rows == 1
    assert rows[0].certificate_number == "12345"

    # Binary bytes rejected cleanly with ValueError
    with pytest.raises(ValueError):
        parse_csv_bytes(b"PNG\x00\x00binary\r\n", filename="bad.csv")

    # Bencoded .torrent bytes rejected cleanly with ValueError mentioning .torrent
    fake_torrent = b"d4:infod6:lengthi100e4:name5:a.mkvee"
    with pytest.raises(ValueError) as exc:
        parse_csv_bytes(fake_torrent, filename="CHARADE.csv")
    assert ".torrent" in str(exc.value).lower()


def test_preflight_test_dataset_csv():
    path = PRESETS_CSV_DIR / "0_Тестовый_датасет_перед_прогоном.csv"
    assert path.is_file(), f"Missing pre-flight test CSV: {path}"
    preview, rows = parse_csv_file(path)
    assert preview.total_rows == 12
    assert preview.counts["actionable"] == 12
    assert {r.provider for r in rows} == {"kinogo", "rutracker", "kinopub"}
    rt_charade = next(r for r in rows if r.certificate_number == "221056512")
    assert rt_charade.provider == "rutracker"
    assert rt_charade.source_id == "1820465"
    kp_series = next(r for r in rows if r.certificate_number == "214006625")
    assert kp_series.provider == "kinopub"
    assert kp_series.source_id == "75739"
    assert kp_series.is_series is True


def test_csv_supports_magnet_links():
    raw = (
        "Номер ПУ;Название;Ссылка;Статус\n"
        "MAG001;Magnet Film;magnet:?xt=urn:btih:FE63F7FA266E8F3F812FF637EB9025413CB58D51&dn=Test;найден\n"
    ).encode("utf-8")
    prev, rows = parse_csv_bytes(raw, filename="mag.csv")
    assert prev.counts["actionable"] == 1
    assert rows[0].provider == "rutracker"
    assert rows[0].source_url.startswith("magnet:?xt=urn:btih:")
