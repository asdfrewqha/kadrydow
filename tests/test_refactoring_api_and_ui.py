"""Tests for refactored backend services, monotonic WS sync, bulk API, filters, and modular UI."""
from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.db import PipelineDB
from app.main import create_app
from app.models import ParsedCsvRow


def _make_row(idx: int, provider: str = "kinopub") -> ParsedCsvRow:
    return ParsedCsvRow(
        row_number=idx,
        certificate_number=f"C{idx:04d}",
        item_id=f"REF_{idx:04d}",
        title=f"Refactor Film {idx}",
        provider=provider,  # type: ignore[arg-type]
        source_url=f"https://example.com/{idx}",
        classification="ready_verified",
    )


def test_monotonic_timestamps_and_tasks_updated_since(tmp_path: Path):
    db = PipelineDB(db_path=tmp_path / "mono.db")
    try:
        db.add_tasks_from_csv([_make_row(1), _make_row(2)])
        t1 = db.get_task_by_item_id("REF_0001")
        t2 = db.get_task_by_item_id("REF_0002")
        assert t1 is not None and t2 is not None

        cursor = db.latest_task_timestamp()
        assert db.tasks_updated_since(cursor) == []

        # Rapid sequential updates within the same millisecond must stay strictly ordered
        u1 = db.update_task(t1.id, message="Step A")
        u2 = db.update_task(t1.id, message="Step B")
        u3 = db.update_task(t2.id, message="Step C")
        assert u1 is not None and u2 is not None and u3 is not None
        assert cursor < u1.updated_at < u2.updated_at < u3.updated_at

        delta = db.tasks_updated_since(cursor)
        assert len(delta) == 2
        next_cursor = max(t.updated_at for t in delta)
        # No idle WebSocket storm when nothing changes
        assert db.tasks_updated_since(next_cursor) == []
    finally:
        db.close()


def test_task_provider_filter_detail_bulk_and_extended_settings(tmp_path: Path):
    app = create_app(db_path=tmp_path / "bulk.db", vault_dir=tmp_path / "vault")
    with TestClient(app) as client:
        db: PipelineDB = app.state.db
        db.add_tasks_from_csv([
            _make_row(1, "kinopub"),
            _make_row(2, "kinopub"),
            _make_row(3, "rutracker"),
            _make_row(4, "kinogo"),
        ])
        t1 = db.get_task_by_item_id("REF_0001")
        t2 = db.get_task_by_item_id("REF_0002")
        t3 = db.get_task_by_item_id("REF_0003")
        t4 = db.get_task_by_item_id("REF_0004")
        assert t1 and t2 and t3 and t4

        # Filter by provider + filtered_total
        r_kp = client.get("/api/tasks?provider=kinopub")
        assert r_kp.status_code == 200
        d_kp = r_kp.json()
        assert d_kp["filtered_total"] == 2
        assert len(d_kp["tasks"]) == 2
        assert all(t["provider"] == "kinopub" for t in d_kp["tasks"])

        # Single task endpoint (200 & 404)
        detail = client.get(f"/api/tasks/{t3.id}")
        assert detail.status_code == 200
        assert detail.json()["item_id"] == "REF_0003"
        assert client.get("/api/tasks/999999").status_code == 404

        # Mark t4 active downloading -> bulk delete/skip must protect active tasks
        db.update_task(t4.id, stage="downloading")

        skip_res = client.post("/api/tasks/bulk", json={"task_ids": [t1.id, t2.id, t4.id], "action": "skip"})
        assert skip_res.status_code == 200
        assert skip_res.json()["affected"] == 2
        assert db.get_task(t1.id).stage == "skipped"
        assert db.get_task(t2.id).stage == "skipped"
        assert db.get_task(t4.id).stage == "downloading"

        retry_res = client.post("/api/tasks/bulk", json={"task_ids": [t1.id], "action": "retry"})
        assert retry_res.status_code == 200
        assert retry_res.json()["affected"] == 1
        assert db.get_task(t1.id).stage == "queued"

        del_res = client.post("/api/tasks/bulk", json={"task_ids": [t2.id, t3.id, t4.id], "action": "delete"})
        assert del_res.status_code == 200
        assert del_res.json()["affected"] == 2
        assert db.get_task(t2.id) is None
        assert db.get_task(t3.id) is None
        assert db.get_task(t4.id) is not None

        # Extended encoding/stills settings roundtrip
        put = client.put(
            "/api/settings",
            json={
                "video_crf": 24,
                "scene_threshold": 0.35,
                "stills_max_width": 1280,
                "chunk_seconds": 180,
                "max_retries": 5,
                "prefer_sdr": False,
                "auto_expand_series": False,
            },
        )
        assert put.status_code == 200
        s = put.json()
        assert s["video_crf"] == 24
        assert s["scene_threshold"] == 0.35
        assert s["stills_max_width"] == 1280
        assert s["chunk_seconds"] == 180
        assert s["max_retries"] == 5
        assert s["prefer_sdr"] is False
        assert s["auto_expand_series"] is False


def test_modular_frontend_assets_served_no_store_and_lf(tmp_path: Path):
    assets = [
        "/static/styles.css",
        "/static/app.js",
        "/static/js/state.js",
        "/static/js/api.js",
        "/static/js/toast.js",
        "/static/js/modals.js",
        "/static/js/settings.js",
        "/static/js/auth.js",
        "/static/js/csv.js",
        "/static/js/queue.js",
    ]
    app = create_app(db_path=tmp_path / "ui.db", vault_dir=tmp_path / "vault")
    with TestClient(app) as client:
        html = client.get("/")
        assert html.status_code == 200
        assert 'type="module"' in html.text
        for url in assets:
            resp = client.get(url)
            assert resp.status_code == 200, f"Failed asset: {url}"
            assert "no-store" in (resp.headers.get("cache-control") or "").lower()

    # Verify LF line endings across all refactored source and static files
    files_to_check = [
        PIPELINE_ROOT / "app" / "main.py",
        PIPELINE_ROOT / "app" / "db.py",
        PIPELINE_ROOT / "app" / "models.py",
        PIPELINE_ROOT / "app" / "worker.py",
        *sorted((PIPELINE_ROOT / "app" / "services").glob("*.py")),
        *sorted((PIPELINE_ROOT / "app" / "api").glob("*.py")),
        PIPELINE_ROOT / "static" / "index.html",
        PIPELINE_ROOT / "static" / "styles.css",
        PIPELINE_ROOT / "static" / "app.js",
        *sorted((PIPELINE_ROOT / "static" / "js").glob("*.js")),
        Path(__file__),
    ]
    for fp in files_to_check:
        raw = fp.read_bytes()
        assert b"\r" not in raw, f"Expected pure LF in {fp}"


def test_docker_env_git_fallback_and_is_docker_flag(tmp_path: Path, monkeypatch):
    import app.services.system_service as sys_svc

    monkeypatch.setattr(sys_svc, "_run_git", lambda *_args: "")
    monkeypatch.setenv("KADRO_GIT_BRANCH", "feat/docker-check")
    monkeypatch.setenv("KADRO_GIT_COMMIT", "abc1234")
    monkeypatch.setenv("KADRO_GIT_TAG", "v3.1.0-test")
    monkeypatch.setenv("KADRO_DOCKER", "1")

    info = sys_svc.get_git_version_info(force=True)
    assert info == {"branch": "feat/docker-check", "commit": "abc1234", "tag": "v3.1.0-test"}

    app = create_app(db_path=tmp_path / "dock_flag.db", vault_dir=tmp_path / "vault")
    with TestClient(app) as client:
        st = client.get("/api/system/status")
        assert st.status_code == 200
        data = st.json()
        assert data["is_docker"] is True
        assert data["disk_git_version"]["commit"] == "abc1234"

    # Check LF endings on Docker config and shell launcher
    for rel in (
        "Dockerfile",
        ".dockerignore",
        "docker-compose.yml",
        "docker-compose.mac.yml",
        "Start_Mac.command",
        "start_docker_mac_linux.sh",
        "requirements.txt",
    ):
        assert b"\r" not in (PIPELINE_ROOT / rel).read_bytes(), f"Expected pure LF in {rel}"
    # Check CRLF on Start_Docker_Windows.bat
    assert b"\r\n" in (PIPELINE_ROOT / "Start_Docker_Windows.bat").read_bytes()


def test_macos_docker_roots_symlink_filter_and_cross_os_db_migration(tmp_path: Path, monkeypatch):
    import subprocess
    import app.config as cfg_mod
    from app.models import AppSettings

    # Emulate macOS Docker container: /Users/alex, /Users/Shared, /Volumes/ExternalSSD, /Volumes/Macintosh HD -> /
    users_dir = tmp_path / "Users"
    volumes_dir = tmp_path / "Volumes"
    data_dir = tmp_path / "data"
    alex_dir = users_dir / "alex"
    shared_dir = users_dir / "Shared"
    ssd_dir = volumes_dir / "ExternalSSD"
    root_link = volumes_dir / "Macintosh HD"
    for d in (alex_dir, shared_dir, ssd_dir, data_dir):
        d.mkdir(parents=True)

    orig_is_dir = Path.is_dir
    orig_iterdir = Path.iterdir
    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve

    def fake_is_dir(self: Path) -> bool:
        s = str(self).replace("\\", "/")
        if s == "/host_drives":
            return False
        if s == "/Users":
            return True
        if s == "/Volumes":
            return True
        if s in ("/mnt", "/media", "/run/media"):
            return False
        return orig_is_dir(self)

    def fake_iterdir(self: Path):
        s = str(self).replace("\\", "/")
        if s == "/Users":
            return iter([alex_dir, shared_dir])
        if s == "/Volumes":
            return iter([ssd_dir, root_link])
        return orig_iterdir(self)

    def fake_is_symlink(self: Path) -> bool:
        if self == root_link:
            return True
        return orig_is_symlink(self)

    def fake_resolve(self: Path, strict: bool = False):
        if self == root_link:
            return Path("/")
        return orig_resolve(self, strict=strict)

    monkeypatch.setenv("KADRO_DOCKER", "1")
    monkeypatch.setattr(cfg_mod, "is_windows", lambda: False)
    monkeypatch.setattr(cfg_mod, "DATA_DIR", data_dir)
    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(
        cfg_mod,
        "get_disk_usage",
        lambda p: {"path": p, "exists": True, "free_gb": 100.0, "total_gb": 500.0, "used_percent": 80.0},
    )

    roots = cfg_mod.list_system_roots()
    names = [r["name"] for r in roots]
    assert "Mac: alex" in names
    assert "ExternalSSD" in names
    assert "Папка проекта (data)" in names
    assert not any("Shared" in n for n in names)
    assert not any("Macintosh HD" in n for n in names)

    # DB copied from Windows to macOS Docker must auto-reset Windows paths to defaults
    db = PipelineDB(db_path=tmp_path / "mac_mig.db")
    try:
        db.save_settings(
            AppSettings(
                disk1_path="E:\\Movies\\d1",
                disk2_path="/host_drives/c/d2",
                disk3_path="/Volumes/ExternalSSD",
            )
        )
        loaded = db.get_settings()
        assert not loaded.disk1_path.startswith("E:")
        assert not loaded.disk2_path.startswith("/host_drives/")
        assert loaded.disk3_path == "/Volumes/ExternalSSD"
    finally:
        db.close()

    # Verify executable git mode (100755) for macOS/Linux scripts
    for script in ("Start_Mac.command", "start_docker_mac_linux.sh", "deploy_mac_linux.sh"):
        out = subprocess.run(
            ["git", "ls-files", "-s", script],
            cwd=str(PIPELINE_ROOT),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert out.startswith("100755 "), f"Expected mode 100755 for {script}, got: {out}"


