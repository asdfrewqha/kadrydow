"""FastAPI REST, built-in/user CSV catalog, WebSocket, and git_deploy smoke tests."""
from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

import app.main as main_mod
from app.main import create_app
from app.port_guard import ensure_port_free


def _bencode_local(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode()
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode() + obj
    if isinstance(obj, str):
        b = obj.encode("utf-8")
        return f"{len(b)}:".encode() + b
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode_local(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(
            ((k.encode("utf-8") if isinstance(k, str) else k, v) for k, v in obj.items()),
            key=lambda kv: kv[0],
        )
        return b"d" + b"".join(_bencode_local(k) + _bencode_local(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


def test_api_endpoints_catalog_and_websocket(tmp_path: Path, monkeypatch):
    # Isolate user CSV library into tmp_path so tests never pollute data/csv_library/
    tmp_user_csv = tmp_path / "csv_library"
    tmp_user_csv.mkdir()
    monkeypatch.setattr(main_mod, "USER_CSV_DIR", tmp_user_csv)

    app = create_app(db_path=tmp_path / "api.db", vault_dir=tmp_path / "vault")
    with TestClient(app) as client:
        # SPA index
        r = client.get("/")
        assert r.status_code == 200
        assert "KadroPipeline" in r.text

        # System status incl. git_version & torrent readiness
        st = client.get("/api/system/status")
        assert st.status_code == 200
        sdata = st.json()
        assert "binaries" in sdata
        assert "torrent_ready" in sdata["binaries"]
        assert "all_ready" in sdata["binaries"]
        assert "disks" in sdata
        assert "git_version" in sdata

        # FS roots
        roots = client.get("/api/fs/roots")
        assert roots.status_code == 200
        assert len(roots.json()["roots"]) >= 1

        # Settings update
        d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
        put = client.put(
            "/api/settings",
            json={
                "disk1_path": str(d1),
                "disk2_path": str(d2),
                "disk3_path": str(d3),
                "delete_source_after_processing": True,
            },
        )
        assert put.status_code == 200
        assert put.json()["disk1_path"] == str(d1)

        # Built-in CSV catalog
        cat = client.get("/api/csv/catalog")
        assert cat.status_code == 200
        builtin_names = [f["name"] for f in cat.json()["builtin"]]
        assert "2_Сериалы_kinopub.csv" in builtin_names
        assert "3_Общественное_достояние_США_rutracker_results_1.csv" in builtin_names
        assert "kinogo-results (1).csv" in builtin_names

        # Built-in CSVs cannot be deleted
        del_builtin = client.delete("/api/csv/catalog/2_Сериалы_kinopub.csv")
        assert del_builtin.status_code == 400

        # Upload custom CSV -> saved into user library -> preview -> import -> delete
        sample_csv = (
            "Номер ПУ;Название;Кинопаб ссылка;Кинопаб статус\n"
            "9990001;Тест 1;https://kino.watch/item/view/1;вероятно\n"
            "9990002;Тест 2;;нет\n"
        ).encode("utf-8")
        prev = client.post(
            "/api/csv/preview",
            files={"file": ("my_custom_list.csv", sample_csv, "text/csv")},
            data={"save_to_library": "true"},
        )
        assert prev.status_code == 200
        assert prev.json()["counts"]["actionable"] == 1
        saved_name = prev.json()["saved_to_library"]
        assert saved_name == "my_custom_list.csv"

        cat2 = client.get("/api/csv/catalog").json()
        assert any(f["name"] == saved_name for f in cat2["user"])

        imp = client.post(
            "/api/csv/import",
            data={
                "catalog_file": saved_name,
                "catalog_source": "user",
                "include_needs_check": "true",
                "skip_already_completed": "true",
            },
        )
        assert imp.status_code == 200
        assert imp.json()["added"] == 1

        tasks = client.get("/api/tasks")
        assert tasks.status_code == 200
        assert len(tasks.json()["tasks"]) == 1

        del_user = client.delete(f"/api/csv/catalog/{saved_name}")
        assert del_user.status_code == 200
        assert not any(f["name"] == saved_name for f in del_user.json()["catalog"]["user"])

        # WebSocket initial state
        with client.websocket_connect("/ws") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "queue_state"


def test_no_cache_headers_shutdown_and_torrent_sync(tmp_path: Path):
    torrents_dir = tmp_path / "torrents"
    torrents_dir.mkdir()
    app = create_app(
        db_path=tmp_path / "sync.db",
        vault_dir=tmp_path / "vault",
        torrents_dir=torrents_dir,
    )

    charade_torrent = _bencode_local(
        {
            b"comment": b"https://rutracker.org/forum/viewtopic.php?t=1820465",
            b"info": {b"name": b"Charade (1963).mkv", b"length": 1_500_000_000},
        }
    )

    with TestClient(app) as client:
        # 1. Cache-Control: no-store on SPA, static JS, and API
        for path in ("/", "/static/app.js", "/api/system/status"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert "no-store" in (resp.headers.get("cache-control") or "").lower()

        st = client.get("/api/system/status").json()
        assert "restart_needed" in st
        assert "disk_git_version" in st
        assert st["saved_torrents_count"] == 0

        # 2. Pre-populate two copies of the same RuTracker topic_id torrent and sync
        (torrents_dir / "CHARADE.torrent").write_bytes(charade_torrent)
        (torrents_dir / "t1820465.torrent").write_bytes(charade_torrent)

        sync1 = client.post("/api/torrents/sync")
        assert sync1.status_code == 200
        d1 = sync1.json()
        assert d1["scanned"] == 2
        assert d1["created"] == 1
        assert d1["already_queued"] == 0

        tasks = client.get("/api/tasks").json()["tasks"]
        assert len(tasks) == 1
        assert tasks[0]["item_id"] == "221056512"
        assert "Шарада" in tasks[0]["title"]
        assert tasks[0]["stage"] == "queued"

        # Second sync must report already_queued == 1, created == 0
        sync2 = client.post("/api/torrents/sync").json()
        assert sync2["created"] == 0
        assert sync2["already_queued"] == 1

        # Upload endpoint reports already_queued for same torrent
        up = client.post(
            "/api/torrents/upload",
            files=[("files", ("CHARADE.torrent", charade_torrent, "application/x-bittorrent"))],
        )
        assert up.status_code == 200
        assert up.json()["already_queued"] == 1
        assert up.json()["created"] == 0

        # 3. Graceful shutdown dry-run
        sd = client.post("/api/system/shutdown?dry_run=true")
        assert sd.status_code == 200
        assert sd.json() == {"ok": True, "shutting_down": True}


def test_port_guard_free_and_foreign_socket():
    # Find a free ephemeral port and confirm ensure_port_free reports already_free
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    res_free = ensure_port_free(port=free_port, host="127.0.0.1", timeout=1.0)
    assert res_free["freed"] is True
    assert res_free["was_busy"] is False

    # Bind a dummy foreign TCP server socket and verify port_guard refuses to touch it
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        busy_port = srv.getsockname()[1]
        res_foreign = ensure_port_free(port=busy_port, host="127.0.0.1", timeout=1.0)
        assert res_foreign["freed"] is False
        assert res_foreign["was_busy"] is True
        assert res_foreign["is_kadro"] is False
        assert res_foreign["method"] == "foreign_process"


def test_git_deploy_status_command():
    if not (PIPELINE_ROOT / ".git").exists():
        pytest.skip("Not a git worktree")
    script = PIPELINE_ROOT / "scripts" / "git_deploy.py"
    assert script.is_file()
    proc = subprocess.run(
        [sys.executable, str(script), "status"],
        cwd=str(PIPELINE_ROOT),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0
    assert "Текущая ветка" in proc.stdout
    assert "Релизные теги" in proc.stdout
    tags_proc = subprocess.run(
        ["git", "tag", "--sort=-version:refname", "-l", "v*"],
        cwd=str(PIPELINE_ROOT),
        capture_output=True,
        text=True,
        timeout=10,
    )
    release_list = [ln.strip() for ln in (tags_proc.stdout or "").splitlines() if ln.strip()]
    if release_list:
        assert release_list[0] in proc.stdout


def test_windows_batch_scripts_execute_cleanly():
    for removed in (
        "Install_Windows.bat",
        "Start_Windows.bat",
        "Install_Mac.command",
        "install_linux.sh",
        "start_linux.sh",
    ):
        assert not (PIPELINE_ROOT / removed).exists(), f"Obsolete native script should be removed: {removed}"
    if sys.platform != "win32":
        return
    proc = subprocess.run(
        ["cmd.exe", "/c", "Start_Docker_Windows.bat", "--check"],
        cwd=str(PIPELINE_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"Start_Docker_Windows.bat failed:\n{combined}"
    assert "was unexpected" not in combined.lower(), f"Batch syntax error:\n{combined}"
    assert "CHECK_OK:" in combined


def test_import_all_presets_skips_test_dataset_and_local_generator_endpoint(tmp_path: Path):
    from app.config import BinaryResolver

    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    app = create_app(db_path=tmp_path / "gen.db", vault_dir=tmp_path / "vault")
    with TestClient(app) as client:
        # import-all-presets must skip 0_Тестовый_датасет_перед_прогоном.csv
        imp = client.post("/api/csv/import-all-presets")
        assert imp.status_code == 200
        files = imp.json()["files"]
        assert not any(f.startswith("0_Тестовый_") for f in files)
        assert "2_Сериалы_kinopub.csv" in files
        assert "3_Общественное_достояние_США_rutracker_results_1.csv" in files
        assert "kinogo-results (1).csv" in files

        # Clear queue, configure disks, and test 1-click 8-format local test dataset generator
        client.post("/api/queue/clear-all")
        client.put("/api/settings", json={"disk1_path": str(d1), "disk2_path": str(d2), "disk3_path": str(d3)})

        resolver = BinaryResolver()
        if not resolver.ffmpeg or not resolver.ffprobe:
            pytest.skip("FFmpeg/FFprobe not available")

        gen = client.post("/api/test-dataset/generate?duration_sec=3")
        assert gen.status_code == 200, gen.text
        data = gen.json()
        assert data["count"] == 8
        assert data["added"] == 8
        assert data["total_size_mb"] > 0
        for fmeta in data["files"]:
            assert Path(fmeta["path"]).is_file()
            assert fmeta["size_bytes"] > 1024
        tasks = client.get("/api/tasks").json()["tasks"]
        assert len(tasks) == 8
        assert all(t["provider"] == "local" for t in tasks)

        # Calling generate a second time requeues cleanly instead of duplicating
        gen2 = client.post("/api/test-dataset/generate?duration_sec=3")
        assert gen2.status_code == 200
        assert gen2.json()["added"] == 0
        assert gen2.json()["requeued"] == 8
