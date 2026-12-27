"""FastAPI REST, built-in/user CSV catalog, WebSocket, and git_deploy smoke tests."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

import app.main as main_mod
from app.main import create_app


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


def test_git_deploy_status_command():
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
    assert "v0.0.0-baseline" in proc.stdout


def test_windows_batch_scripts_execute_cleanly():
    if sys.platform != "win32":
        return
    for script_name in ("Install_Windows.bat", "Start_Windows.bat"):
        proc = subprocess.run(
            ["cmd.exe", "/c", script_name, "--check"],
            cwd=str(PIPELINE_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        assert proc.returncode == 0, f"{script_name} failed:\n{combined}"
        assert "was unexpected" not in combined.lower(), f"Batch syntax error in {script_name}:\n{combined}"
        assert "CHECK_OK:" in combined
