"""Tests for v3.0.0: Aria2 RPC client, atomic multi-container DB, parallel downloads, timeouts, and Compose."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from app.db import PipelineDB
from app.models import AppSettings, ParsedCsvRow
from app.providers.aria2_rpc import Aria2RpcClient
from app.providers.base import DownloadProvider, ProviderError, ResolvedMediaItem
from app.security import CredentialVault
from app.worker import PipelineWorker


def _start_mock_aria2_server(mode: str = "complete"):
    state: dict[str, Any] = {
        "calls": [],
        "polls": 0,
        "force_removed": False,
        "mode": mode,
        "secret": "test_secret",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            method = body.get("method", "")
            params = body.get("params") or []
            state["calls"].append(method)

            if not params or params[0] != f"token:{state['secret']}":
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": 1, "message": "Unauthorized"}}
            elif method == "aria2.getVersion":
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "result": {"version": "1.37.0"}}
            elif method in ("aria2.addTorrent", "aria2.addUri"):
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "result": "gid-001"}
            elif method == "aria2.tellStatus":
                state["polls"] += 1
                if state["mode"] == "complete":
                    if state["polls"] == 1:
                        res = {
                            "gid": "gid-001",
                            "status": "active",
                            "completedLength": "500",
                            "totalLength": "1000",
                            "downloadSpeed": "500",
                            "connections": "3",
                            "numSeeders": "2",
                        }
                    else:
                        res = {
                            "gid": "gid-001",
                            "status": "complete",
                            "completedLength": "1000",
                            "totalLength": "1000",
                            "downloadSpeed": "0",
                            "connections": "0",
                            "numSeeders": "0",
                        }
                elif state["mode"] == "stall":
                    res = {
                        "gid": "gid-001",
                        "status": "active",
                        "completedLength": "100",
                        "totalLength": "10000",
                        "downloadSpeed": "0",
                        "connections": "0",
                        "numSeeders": "0",
                    }
                else:  # trickle (never finishes -> hits total timeout)
                    res = {
                        "gid": "gid-001",
                        "status": "active",
                        "completedLength": str(state["polls"] * 10),
                        "totalLength": "1000000",
                        "downloadSpeed": "10",
                        "connections": "1",
                        "numSeeders": "1",
                    }
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "result": res}
            elif method == "aria2.forceRemove":
                state["force_removed"] = True
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "result": "gid-001"}
            elif method == "aria2.removeDownloadResult":
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "result": "OK"}
            else:
                resp = {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Unknown"}}

            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/jsonrpc"
    return server, url, state


def test_aria2_rpc_complete_and_timeouts(tmp_path: Path):
    srv, url, state = _start_mock_aria2_server("complete")
    try:
        rpc = Aria2RpcClient(rpc_url=url, secret="test_secret", poll_interval=0.05)
        assert rpc.ping() is True
        seen_pcts: list[float] = []
        rpc.download_torrent(
            b"d8:announce10:http://a/ae",
            tmp_path / "dl",
            file_indices=[1],
            progress_cb=lambda p, _m: seen_pcts.append(p),
            timeout_seconds=5,
            stall_timeout_seconds=5,
        )
        assert seen_pcts and seen_pcts[0] == pytest.approx(50.0)
        assert "aria2.addTorrent" in state["calls"]
        assert "aria2.removeDownloadResult" in state["calls"]

        # Stall timeout must abort and call forceRemove
        state["mode"] = "stall"
        state["polls"] = 0
        state["force_removed"] = False
        with pytest.raises(ProviderError, match="зависла без прогресса"):
            rpc.download_torrent(
                b"d8:announce10:http://a/ae",
                tmp_path / "dl_stall",
                timeout_seconds=10,
                stall_timeout_seconds=1,
            )
        assert state["force_removed"] is True

        # Total timeout must abort even when bytes slowly trickle in
        state["mode"] = "trickle"
        state["polls"] = 0
        state["force_removed"] = False
        with pytest.raises(ProviderError, match="Превышен таймаут"):
            rpc.download_torrent(
                b"d8:announce10:http://a/ae",
                tmp_path / "dl_total",
                timeout_seconds=1,
                stall_timeout_seconds=10,
            )
        assert state["force_removed"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_db_atomic_claim_recovery_and_heartbeats(tmp_path: Path):
    db_file = tmp_path / "pipe.db"
    db = PipelineDB(db_path=db_file)
    try:
        rows = [
            ParsedCsvRow(
                row_number=i,
                certificate_number=f"C{i}",
                item_id=f"T{i:03d}",
                title=f"Film {i}",
                provider="generic",
                source_url=f"https://example.com/{i}.mp4",
                classification="ready_verified",
            )
            for i in range(1, 13)
        ]
        db.add_tasks_from_csv(rows)

        claimed_ids: list[int] = []
        lock = threading.Lock()

        def _claim_all() -> None:
            local_db = PipelineDB(db_path=db_file, recover_on_init=False)
            try:
                while True:
                    t = local_db.claim_next_task("queued", "downloading", "busy")
                    if t is None:
                        break
                    with lock:
                        claimed_ids.append(t.id)
            finally:
                local_db.close()

        threads = [threading.Thread(target=_claim_all) for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert len(claimed_ids) == 12
        assert len(set(claimed_ids)) == 12

        # Stage-aware recovery on restart
        t1, t2, t3 = claimed_ids[0], claimed_ids[1], claimed_ids[2]
        db.update_task(t1, stage="downloading")
        db.update_task(t2, stage="transcoding")
        db.update_task(t3, stage="extracting")

        # Auxiliary container (recover_on_init=False) must NOT touch in-flight stages
        aux = PipelineDB(db_path=db_file, recover_on_init=False)
        assert aux.get_task(t2).stage == "transcoding"
        aux.touch_heartbeat("transcoder", {"active": t2})
        aux.close()

        hbs = db.get_heartbeats(max_age_sec=15.0)
        assert hbs["transcoder"]["online"] is True
        assert hbs["transcoder"]["active"] == t2

        # Comma-separated stage filter
        assert len(db.list_tasks(stage="transcoding,extracting")) == 2

        db.set_queue_enabled(True)
        assert db.is_queue_enabled() is True
        db.set_queue_enabled(False)
        assert db.is_queue_enabled() is False
    finally:
        db.close()

    # Primary restart recovers each stage back to its resumable predecessor
    reopened = PipelineDB(db_path=db_file, recover_on_init=True)
    try:
        assert reopened.get_task(t1).stage == "queued"
        assert reopened.get_task(t2).stage == "downloaded"
        assert reopened.get_task(t3).stage == "transcoded"
    finally:
        reopened.close()


def test_parallel_downloads_and_timeout_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = PipelineDB(db_path=tmp_path / "par.db")
    vault = CredentialVault(vault_dir=tmp_path / "vault")
    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir(parents=True)

    settings = AppSettings(
        disk1_path=str(d1),
        disk2_path=str(d2),
        disk3_path=str(d3),
        parallel_downloads=3,
        download_timeout_seconds=10,
        stall_timeout_seconds=5,
        processing_timeout_seconds=10,
        max_retries=0,
    )
    db.save_settings(settings)

    rows = [
        ParsedCsvRow(
            row_number=1, certificate_number="HANG", item_id="HANG_01", title="Hung Movie",
            provider="generic", source_url="https://example.com/hang.mp4", classification="ready_verified",
        ),
        ParsedCsvRow(
            row_number=2, certificate_number="OK2", item_id="OK_02", title="Good Movie 2",
            provider="generic", source_url="https://example.com/2.mp4", classification="ready_verified",
        ),
        ParsedCsvRow(
            row_number=3, certificate_number="OK3", item_id="OK_03", title="Good Movie 3",
            provider="generic", source_url="https://example.com/3.mp4", classification="ready_verified",
        ),
    ]
    db.add_tasks_from_csv(rows)

    active_cnt = 0
    peak_cnt = 0
    cnt_lock = threading.Lock()

    class FakeProvider(DownloadProvider):
        name = "generic"

        async def resolve(self, task):
            return [ResolvedMediaItem(item_id=task.item_id, title=task.title, download_url=task.source_url, ext=".mp4")]

        def download_item(self, item, dest_dir, progress_cb=None, cancel_event=None):
            nonlocal active_cnt, peak_cnt
            with cnt_lock:
                active_cnt += 1
                peak_cnt = max(peak_cnt, active_cnt)
            try:
                if item.item_id == "HANG_01":
                    for _ in range(50):
                        if cancel_event and cancel_event.is_set():
                            raise InterruptedError("timeout triggered")
                        time.sleep(0.05)
                    raise AssertionError("Hang task should have timed out")
                time.sleep(0.25)
                out = dest_dir / f"{item.item_id}.mp4"
                out.write_bytes(b"0" * 4096)
                return out
            finally:
                with cnt_lock:
                    active_cnt -= 1

    import app.worker as worker_mod
    from app.media.probe import MediaInfo

    def _fake_probe(source, resolver, sample_color_frames=True):
        return MediaInfo(
            path=source,
            duration_seconds=5.0,
            width=1280,
            height=720,
            fps=24.0,
            video_codec="h264",
            pix_fmt="yuv420p",
            color_space="bt709",
            color_transfer="bt709",
            color_primaries="bt709",
            color_range="tv",
            is_hdr=False,
            has_color_metadata=True,
            best_audio_index=None,
        )

    def _fake_transcode(source, dest_mp4, resolver, settings, progress_cb=None, cancel_event=None, source_info=None):
        dest_mp4.parent.mkdir(parents=True, exist_ok=True)
        dest_mp4.write_bytes(b"1" * 4096)
        return _fake_probe(dest_mp4, resolver)

    def _fake_stills(source, output_dir, resolver, *args, **kwargs):
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "p0001w01c1.webp").write_bytes(b"RIFF" + b"0" * 64)
        (output_dir / "catalog.json").write_text(
            json.dumps({"status": "completed", "layout": "flat", "frame_count": 1, "frames": [{"id": "p0001w01c1"}]}),
            encoding="utf-8",
        )
        return {"frame_count": 1, "frames": [{"id": "p0001w01c1"}]}

    monkeypatch.setattr(worker_mod, "probe_media", _fake_probe)
    monkeypatch.setattr(worker_mod, "transcode_to_disk2", _fake_transcode)
    monkeypatch.setattr(worker_mod, "extract_stills_to_disk3", _fake_stills)
    monkeypatch.setattr(worker_mod, "is_disk2_ready", lambda p: Path(p).is_file() and Path(p).stat().st_size > 100)
    monkeypatch.setattr(worker_mod, "is_disk3_ready", lambda p: (Path(p) / "catalog.json").is_file())

    # Override per-task download timeout to 0.5s directly so test runs fast
    worker = PipelineWorker(db=db, vault=vault, role="all")
    orig_make = worker._make_provider
    worker._make_provider = lambda name, s, r: FakeProvider(s, vault, r)  # type: ignore[method-assign]
    # Monkeypatch _TaskCancelToken default so download timeout fires quickly for HANG_01
    orig_token = worker_mod._TaskCancelToken

    class FastToken(orig_token):
        def __init__(self, global_cancel, timeout_seconds=None):
            super().__init__(global_cancel, timeout_seconds=0.5 if timeout_seconds == 10.0 else timeout_seconds)

    monkeypatch.setattr(worker_mod, "_TaskCancelToken", FastToken)

    async def _run():
        await worker.start()
        for _ in range(80):
            if not worker.is_running:
                break
            await asyncio.sleep(0.1)
        await worker.pause()
        await worker.stop_background_sync()

    try:
        asyncio.run(_run())
        assert peak_cnt >= 2, f"Expected parallel downloads >= 2, got {peak_cnt}"
        hang_t = db.get_task_by_item_id("HANG_01")
        ok2_t = db.get_task_by_item_id("OK_02")
        ok3_t = db.get_task_by_item_id("OK_03")
        assert hang_t is not None and hang_t.stage == "failed"
        assert "таймаут" in hang_t.error.lower()
        assert ok2_t is not None and ok2_t.stage == "completed"
        assert ok3_t is not None and ok3_t.stage == "completed"
        assert ok2_t.source_deleted is True
        assert ok3_t.source_deleted is True
    finally:
        worker._make_provider = orig_make  # type: ignore[method-assign]
        db.close()


def test_docker_compose_four_services_and_lf_endings():
    root = Path(__file__).resolve().parent.parent
    compose_files = [
        root / "docker-compose.yml",
        root / "docker-compose.windows.yml",
        root / "docker-compose.mac.yml",
        root / "docker-compose.linux.yml",
        root / ".github" / "workflows" / "ci.yml",
    ]
    for cf in compose_files:
        raw = cf.read_bytes()
        assert b"\r" not in raw, f"Expected pure LF in {cf.name}"

    base_txt = (root / "docker-compose.yml").read_text(encoding="utf-8")
    for svc in ("bittorrent:", "web:", "transcoder:", "stills:"):
        assert svc in base_txt, f"Missing service {svc} in docker-compose.yml"
    assert "kadro-pipeline:local" in base_txt

    for ov in ("docker-compose.windows.yml", "docker-compose.mac.yml", "docker-compose.linux.yml"):
        ov_txt = (root / ov).read_text(encoding="utf-8")
        for svc in ("bittorrent:", "web:", "transcoder:", "stills:"):
            assert svc in ov_txt, f"Missing service {svc} in {ov}"

    if shutil.which("docker"):
        for args in (
            ["docker", "compose", "-f", "docker-compose.yml", "config", "--quiet"],
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.windows.yml", "config", "--quiet"],
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.mac.yml", "config", "--quiet"],
            ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.linux.yml", "config", "--quiet"],
        ):
            proc = subprocess.run(args, cwd=str(root), capture_output=True, text=True)
            assert proc.returncode == 0, f"Compose config failed: {' '.join(args)}\n{proc.stderr}"
