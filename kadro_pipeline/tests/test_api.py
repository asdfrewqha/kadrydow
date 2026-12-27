"""FastAPI REST, WebSocket, and git_deploy smoke tests."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = PIPELINE_ROOT.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.main import create_app


def test_api_endpoints_and_websocket(tmp_path: Path):
    app = create_app(db_path=tmp_path / "api.db", vault_dir=tmp_path / "vault")
    with TestClient(app) as client:
        # SPA index
        r = client.get("/")
        assert r.status_code == 200
        assert "KadroPipeline" in r.text

        # System status incl. git_version
        st = client.get("/api/system/status")
        assert st.status_code == 200
        sdata = st.json()
        assert "binaries" in sdata
        assert "disks" in sdata
        assert "git_version" in sdata
        assert "branch" in sdata["git_version"]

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

        # Workspace CSV list
        wfiles = client.get("/api/csv/workspace-files")
        assert wfiles.status_code == 200
        names = [f["name"] for f in wfiles.json()["files"]]
        assert "2_Сериалы_kinopub.csv" in names

        # Preview & import CSV bytes
        sample_csv = (
            "Номер ПУ;Название;Кинопаб ссылка;Кинопаб статус\n"
            "9990001;Тест 1;https://kino.watch/item/view/1;вероятно\n"
            "9990002;Тест 2;;нет\n"
        ).encode("utf-8")
        prev = client.post(
            "/api/csv/preview",
            files={"file": ("sample.csv", sample_csv, "text/csv")},
        )
        assert prev.status_code == 200
        assert prev.json()["counts"]["actionable"] == 1

        imp = client.post(
            "/api/csv/import",
            files={"file": ("sample.csv", sample_csv, "text/csv")},
            data={"include_needs_check": "true", "skip_already_completed": "true"},
        )
        assert imp.status_code == 200
        assert imp.json()["added"] == 1

        tasks = client.get("/api/tasks")
        assert tasks.status_code == 200
        assert len(tasks.json()["tasks"]) == 1

        # WebSocket initial state
        with client.websocket_connect("/ws") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "queue_state"


def test_git_deploy_status_command():
    script = WORKSPACE_ROOT / "scripts" / "git_deploy.py"
    assert script.is_file()
    proc = subprocess.run(
        [sys.executable, str(script), "status"],
        cwd=str(WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0
    assert "Текущая ветка" in proc.stdout
    assert "v0.0.0-baseline" in proc.stdout
