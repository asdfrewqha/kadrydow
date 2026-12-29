"""Automatic CSV parser, validator, non-video filter, and disk dedup auditor."""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Optional

from app.config import sanitize_filename
from app.models import AppSettings, CsvPreviewResult, ParsedCsvRow, ProviderName
from app.providers.bencode import is_torrent_bytes

AUDIO_ONLY_RE = re.compile(
    r"(\bmp3\s*\(tracks\)|\bflac\s*\(tracks\)|\bape\s*\(tracks\)|аудиокнига|\baudiobook\b|\bost\b.*mp3|\(blues\)|\(rock\)|\(jazz\))",
    re.IGNORECASE,
)
VIDEO_MARKER_RE = re.compile(
    r"\b(dvdrip|bdrip|bdremux|webrip|web-dl|tvrip|vhsrip|dvd5|dvd9|hdtv|hdrip|satrip|dvdscr|camrip|1080p|720p|480p|2160p|4k|avc|hevc|x264|x265|mpeg|mkv|avi|mp4)\b",
    re.IGNORECASE,
)
VERIFIED_STATUSES = {
    "найден",
    "найдено",
    "вероятное совпадение",
    "подтвержден",
    "подтверждён",
    "ok",
    "confirmed",
    "да",
    "found",
    "ready",
}
NEEDS_CHECK_STATUSES = {
    "проверить",
    "вероятно",
    "check",
    "review",
    "maybe",
}
NEGATIVE_STATUSES = {
    "",
    "нет",
    "не найден",
    "не найдено",
    "не проверен",
    "не искали",
    "ожидает",
    "not found",
    "none",
    "skip",
}
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".m4v", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg", ".vob")


def detect_encoding_and_text(raw_bytes: bytes) -> tuple[str, str]:
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return enc, raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return "utf-8-replace", raw_bytes.decode("utf-8", errors="replace")


def detect_delimiter(sample_text: str) -> str:
    first_lines = "\n".join(sample_text.splitlines()[:5])
    if first_lines.count(";") >= first_lines.count(",") and first_lines.count(";") >= first_lines.count("\t"):
        return ";"
    if first_lines.count("\t") > first_lines.count(","):
        return "\t"
    try:
        dialect = csv.Sniffer().sniff(first_lines, delimiters=";,\t")
        return dialect.delimiter
    except csv.Error:
        return ";"


def _norm(val: Optional[str]) -> str:
    return (val or "").strip()


def _parse_year(row: dict[str, str]) -> Optional[int]:
    for key in ("Год производства", "Год релиза", "Киного год", "year", "Год"):
        raw = _norm(row.get(key))
        m = re.search(r"\b(18[89]\d|19\d\d|20\d\d)\b", raw)
        if m:
            return int(m.group(1))
    return None


def _is_audio_only_candidate(candidate_title: str) -> bool:
    if not candidate_title:
        return False
    return bool(AUDIO_ONLY_RE.search(candidate_title)) and not bool(VIDEO_MARKER_RE.search(candidate_title))


def check_item_disk_state(item_id: str, settings: Optional[AppSettings]) -> dict[str, bool]:
    """Check whether Disk 1 source, Disk 2 MP4, and Disk 3 Kadroteka stills already exist."""
    if not settings:
        return {"disk1": False, "disk2": False, "disk3": False, "completed": False}
    has_d1 = False
    if settings.disk1_path:
        d1 = Path(settings.disk1_path)
        if d1.is_dir():
            for ext in VIDEO_EXTENSIONS:
                if (d1 / f"{item_id}{ext}").is_file():
                    has_d1 = True
                    break

    has_d2 = False
    if settings.disk2_path:
        d2_file = Path(settings.disk2_path) / f"{item_id}.mp4"
        try:
            has_d2 = d2_file.is_file() and d2_file.stat().st_size > 1024
        except OSError:
            has_d2 = False

    has_d3 = False
    if settings.disk3_path:
        job_file = Path(settings.disk3_path) / item_id / "job.json"
        if job_file.is_file():
            try:
                job = json.loads(job_file.read_text(encoding="utf-8"))
                has_d3 = job.get("status") == "awaiting_visual_review"
            except (OSError, ValueError):
                has_d3 = False

    return {
        "disk1": has_d1,
        "disk2": has_d2,
        "disk3": has_d3,
        "completed": has_d2 and has_d3,
    }


def _detect_schema(columns: list[str]) -> str:
    cols_lower = {c.lower().strip() for c in columns}
    if "rt_ссылка" in cols_lower or "rt_лучший_id" in cols_lower or "rt_проверенный_id" in cols_lower:
        return "rutracker"
    if "киного ссылка" in cols_lower or "киного статус" in cols_lower:
        return "kinogo"
    if "кинопаб ссылка" in cols_lower or "кинопаб id" in cols_lower:
        return "kinopub"
    return "generic"


def _classify_status(status_raw: str, has_status_col: bool, force_verified: bool = False) -> tuple[str, str]:
    if force_verified:
        return "ready_verified", "Проверенный ID"
    st = status_raw.strip().lower()
    if st in VERIFIED_STATUSES:
        return "ready_verified", f"Статус: {status_raw}"
    if st in NEEDS_CHECK_STATUSES:
        return "ready_needs_check", f"Статус: {status_raw} (требует внимания)"
    if st in NEGATIVE_STATUSES:
        if not has_status_col:
            return "ready_verified", "Ссылка указана (колонки статуса нет)"
        return "skipped_no_source", f"Статус: {status_raw or 'пусто'}"
    # Unknown non-empty status with a valid URL: allow with review flag
    return "ready_needs_check", f"Нестандартный статус: {status_raw}"


def _extract_source(row: dict[str, str], columns: list[str], schema: str) -> dict[str, str]:
    """Identify the best video download source while strictly ignoring Kinopoisk metadata URLs."""
    # 1. RuTracker priority
    if schema == "rutracker" or any(c.lower().startswith("rt_") for c in columns):
        verified_id = _norm(row.get("RT_проверенный_ID"))
        best_id = _norm(row.get("RT_лучший_ID"))
        rt_url = _norm(row.get("RT_ссылка"))
        rt_status = _norm(row.get("RT_статус"))
        candidate = _norm(row.get("RT_название_кандидата"))
        if verified_id and verified_id.isdigit():
            return {
                "provider": "rutracker",
                "source_id": verified_id,
                "source_url": f"https://rutracker.org/forum/viewtopic.php?t={verified_id}",
                "status_raw": rt_status or "Проверенный ID",
                "candidate_title": candidate,
                "has_status_col": "RT_статус" in row,
                "force_verified": "1",
            }
        if rt_url.startswith("http"):
            sid = best_id
            m = re.search(r"[?&]t=(\d+)", rt_url)
            if m:
                sid = m.group(1)
            return {
                "provider": "rutracker",
                "source_id": sid,
                "source_url": rt_url,
                "status_raw": rt_status,
                "candidate_title": candidate,
                "has_status_col": "RT_статус" in row,
                "force_verified": "",
            }
        if best_id and best_id.isdigit() and rt_status.lower() not in NEGATIVE_STATUSES:
            return {
                "provider": "rutracker",
                "source_id": best_id,
                "source_url": f"https://rutracker.org/forum/viewtopic.php?t={best_id}",
                "status_raw": rt_status,
                "candidate_title": candidate,
                "has_status_col": "RT_статус" in row,
                "force_verified": "",
            }
        return {
            "provider": "rutracker",
            "source_id": "",
            "source_url": "",
            "status_raw": rt_status,
            "candidate_title": candidate,
            "has_status_col": "1",
            "force_verified": "",
        }

    # 2. Kinopub check (only if actual link or numeric ID exists; ignore empty 'не искали' in kinogo CSVs)
    kp_url = _norm(row.get("Кинопаб ссылка"))
    kp_id = _norm(row.get("Кинопаб ID"))
    kp_status = _norm(row.get("Кинопаб статус"))
    kp_found = _norm(row.get("Кинопаб найдено"))
    if kp_url.startswith("http") or (kp_id and kp_id.isdigit()):
        sid = kp_id
        if not sid and kp_url:
            m = re.search(r"/view/(\d+)", kp_url)
            if m:
                sid = m.group(1)
        url = kp_url if kp_url.startswith("http") else f"https://kino.watch/item/view/{sid}"
        return {
            "provider": "kinopub",
            "source_id": sid,
            "source_url": url,
            "status_raw": kp_status,
            "candidate_title": kp_found,
            "has_status_col": "Кинопаб статус" in row,
            "force_verified": "",
        }

    # 3. Kinogo check
    kg_url = _norm(row.get("Киного ссылка"))
    kg_status = _norm(row.get("Киного статус"))
    kg_title = _norm(row.get("Киного название"))
    if schema == "kinogo" or "Киного ссылка" in row:
        if kg_url.startswith("http"):
            return {
                "provider": "kinogo",
                "source_id": "",
                "source_url": kg_url,
                "status_raw": kg_status,
                "candidate_title": kg_title,
                "has_status_col": "Киного статус" in row,
                "force_verified": "",
            }
        return {
            "provider": "kinogo",
            "source_id": "",
            "source_url": "",
            "status_raw": kg_status,
            "candidate_title": kg_title,
            "has_status_col": "1",
            "force_verified": "",
        }

    # 4. Generic CSV fallback (explicitly excluding Kinopoisk metadata URLs!)
    for col in columns:
        cl = col.lower().strip()
        if "кинопоиск" in cl or "kinopoisk" in cl:
            continue
        if any(tok in cl for tok in ("url", "link", "ссылка")):
            val = _norm(row.get(col))
            if val.startswith("http") and "kinopoisk.ru" not in val.lower():
                prov: ProviderName = "generic"
                sid = _norm(row.get("ID источника") or row.get("source_id"))
                vl = val.lower()
                if "kino.watch" in vl or "kinopub" in vl:
                    prov = "kinopub"
                    if not sid:
                        m = re.search(r"/view/(\d+)", val)
                        if m:
                            sid = m.group(1)
                elif "rutracker" in vl:
                    prov = "rutracker"
                    if not sid:
                        m = re.search(r"[?&]t=(\d+)", val)
                        if m:
                            sid = m.group(1)
                elif "kinogo" in vl:
                    prov = "kinogo"
                st = _norm(row.get("Статус") or row.get("status"))
                has_st = "Статус" in row or "status" in row
                return {
                    "provider": prov,
                    "source_id": sid,
                    "source_url": val,
                    "status_raw": st,
                    "candidate_title": "",
                    "has_status_col": "1" if has_st else "",
                    "force_verified": "",
                }

    return {
        "provider": "kinopub" if schema == "kinopub" else "generic",
        "source_id": "",
        "source_url": "",
        "status_raw": kp_status,
        "candidate_title": "",
        "has_status_col": "1",
        "force_verified": "",
    }


def parse_csv_bytes(
    raw_bytes: bytes,
    filename: str = "upload.csv",
    settings: Optional[AppSettings] = None,
) -> tuple[CsvPreviewResult, list[ParsedCsvRow]]:
    """Parse every row of a CSV file, classify it, and check Disk 1-3 completion status."""
    if is_torrent_bytes(raw_bytes):
        raise ValueError("Это .torrent файл, а не CSV-таблица.")
    if b"\x00" in raw_bytes[:8192]:
        raise ValueError("Файл является бинарным, ожидается текстовый CSV.")

    encoding, text = detect_encoding_and_text(raw_bytes)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    delimiter = detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        columns = [c.strip() for c in (reader.fieldnames or []) if c is not None]
        raw_rows = list(reader)
    except csv.Error as exc:
        raise ValueError(f"Ошибка структуры CSV: {exc}") from exc
    schema = _detect_schema(columns)

    all_rows: list[ParsedCsvRow] = []
    counts = {
        "total": 0,
        "ready_verified": 0,
        "ready_needs_check": 0,
        "actionable": 0,
        "already_completed": 0,
        "has_disk1_source": 0,
        "skipped_no_source": 0,
        "skipped_non_video": 0,
        "invalid": 0,
    }

    sample_ready: list[ParsedCsvRow] = []
    sample_skipped: list[ParsedCsvRow] = []
    sample_non_video: list[ParsedCsvRow] = []
    sample_invalid: list[ParsedCsvRow] = []

    cert_keys = ("Номер ПУ", "ПУ", "certificate_number", "cert_id", "ID")
    for idx, raw_row in enumerate(raw_rows, start=2):
        # Clean keys in case of trailing spaces
        row = {k.strip(): (v or "") for k, v in raw_row.items() if k is not None}
        counts["total"] += 1

        cert_raw = ""
        for ck in cert_keys:
            if ck in row and _norm(row.get(ck)):
                cert_raw = _norm(row.get(ck))
                break

        title = _norm(row.get("Название") or row.get("title") or row.get("Оригинальное название"))
        orig_title = _norm(row.get("Оригинальное название") or row.get("original_title"))
        media_type = _norm(row.get("Тип") or row.get("type"))
        is_series = "сериал" in media_type.lower() or "series" in media_type.lower()
        year = _parse_year(row)

        if not cert_raw:
            parsed = ParsedCsvRow(
                row_number=idx,
                certificate_number="",
                item_id="",
                title=title or orig_title or f"Строка {idx}",
                original_title=orig_title,
                year=year,
                is_series=is_series,
                media_type=media_type,
                classification="invalid",
                reason="Отсутствует «Номер ПУ»",
            )
            counts["invalid"] += 1
            if len(sample_invalid) < 15:
                sample_invalid.append(parsed)
            all_rows.append(parsed)
            continue

        cert_safe = sanitize_filename(cert_raw)
        src = _extract_source(row, columns, schema)
        provider: ProviderName = src["provider"]  # type: ignore[assignment]
        source_url = src["source_url"]
        source_id = src["source_id"]
        status_raw = src["status_raw"]
        candidate = src["candidate_title"]

        if not source_url and not source_id:
            classification = "skipped_no_source"
            reason = f"Нет ссылки/ID ({status_raw})" if status_raw else "Нет ссылки/ID"
        elif _is_audio_only_candidate(candidate):
            classification = "skipped_non_video"
            reason = f"Только аудиоальбом/треки без видео: {candidate[:80]}"
        else:
            classification, reason = _classify_status(
                status_raw,
                has_status_col=bool(src["has_status_col"]),
                force_verified=bool(src["force_verified"]),
            )

        disk_state = {"disk1": False, "disk2": False, "disk3": False, "completed": False}
        if classification in ("ready_verified", "ready_needs_check"):
            disk_state = check_item_disk_state(cert_safe, settings)
            if disk_state["completed"]:
                counts["already_completed"] += 1
            if disk_state["disk1"]:
                counts["has_disk1_source"] += 1
            counts["actionable"] += 1

        counts[classification] += 1
        parsed = ParsedCsvRow(
            row_number=idx,
            certificate_number=cert_safe,
            item_id=cert_safe,
            title=title or orig_title or cert_safe,
            original_title=orig_title,
            year=year,
            is_series=is_series,
            media_type=media_type,
            provider=provider,
            source_url=source_url,
            source_id=source_id,
            status_raw=status_raw,
            candidate_title=candidate,
            classification=classification,  # type: ignore[arg-type]
            reason=reason,
            already_completed=disk_state["completed"],
            has_disk1_source=disk_state["disk1"],
            has_disk2_video=disk_state["disk2"],
            has_disk3_stills=disk_state["disk3"],
        )
        all_rows.append(parsed)

        if classification in ("ready_verified", "ready_needs_check") and len(sample_ready) < 25:
            sample_ready.append(parsed)
        elif classification == "skipped_non_video" and len(sample_non_video) < 15:
            sample_non_video.append(parsed)
        elif classification == "skipped_no_source" and len(sample_skipped) < 10:
            sample_skipped.append(parsed)

    preview = CsvPreviewResult(
        filename=filename,
        encoding=encoding,
        delimiter=delimiter,
        total_rows=counts["total"],
        detected_schema=schema,
        columns=columns,
        counts=counts,
        sample_ready=sample_ready,
        sample_skipped=sample_skipped,
        sample_non_video=sample_non_video,
        sample_invalid=sample_invalid,
    )
    return preview, all_rows


def parse_csv_file(path: Path, settings: Optional[AppSettings] = None) -> tuple[CsvPreviewResult, list[ParsedCsvRow]]:
    return parse_csv_bytes(path.read_bytes(), filename=path.name, settings=settings)
