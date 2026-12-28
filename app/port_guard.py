"""Ensure localhost:PORT is free before launching KadroPipeline by stopping only older KadroPipeline instances."""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _direct_opener() -> urllib.request.OpenerDirector:
    # Always bypass system HTTP/SOCKS proxies for loopback health/shutdown probes.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_kadropipeline(host: str, port: int, timeout: float = 1.2) -> bool:
    url = f"http://{host}:{port}/api/system/status"
    try:
        req = urllib.request.Request(url, method="GET")
        with _direct_opener().open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 0) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and {"binaries", "disks", "queue"}.issubset(data.keys())
    except (OSError, ValueError, urllib.error.URLError):
        return False


def request_graceful_shutdown(host: str, port: int, timeout: float = 1.5) -> bool:
    url = f"http://{host}:{port}/api/system/shutdown"
    try:
        req = urllib.request.Request(url, data=b"", method="POST")
        with _direct_opener().open(req, timeout=timeout) as resp:
            return getattr(resp, "status", 0) == 200
    except (OSError, urllib.error.URLError):
        return False


def find_listening_pids(port: int) -> list[int]:
    my_pid = os.getpid()
    pids: list[int] = []
    seen: set[int] = set()

    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            port_suffix = f":{port}"
            for line in (proc.stdout or "").splitlines():
                parts = line.split()
                if len(parts) < 5:
                    continue
                proto, local_addr, state, pid_str = parts[0], parts[1], parts[3], parts[-1]
                if proto.upper() != "TCP" or state.upper() != "LISTENING":
                    continue
                if not local_addr.endswith(port_suffix):
                    continue
                if pid_str.isdigit():
                    pid = int(pid_str)
                    if pid > 0 and pid != my_pid and pid not in seen:
                        seen.add(pid)
                        pids.append(pid)
        except Exception:
            return []
        return pids

    # POSIX: try lsof first, then fuser
    for cmd in (["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], ["fuser", f"{port}/tcp"]):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            out = (proc.stdout or "") + " " + (proc.stderr or "")
            for tok in re.findall(r"\b(\d+)\b", out):
                pid = int(tok)
                if pid > 0 and pid != my_pid and pid not in seen:
                    seen.add(pid)
                    pids.append(pid)
            if pids:
                return pids
        except Exception:
            continue
    return pids


def terminate_pids(pids: list[int]) -> None:
    for pid in pids:
        if pid <= 0 or pid == os.getpid():
            continue
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                continue
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                continue
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


def _wait_until_closed(host: str, port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_port_open(host, port):
            return True
        time.sleep(0.15)
    return not is_port_open(host, port)


def ensure_port_free(port: int = 8780, host: str = "127.0.0.1", timeout: float = 6.0) -> dict[str, Any]:
    if not is_port_open(host, port):
        return {"freed": True, "was_busy": False, "is_kadro": False, "method": "already_free"}

    if not probe_kadropipeline(host, port):
        return {"freed": False, "was_busy": True, "is_kadro": False, "method": "foreign_process"}

    if request_graceful_shutdown(host, port):
        if _wait_until_closed(host, port, min(2.0, timeout)):
            return {"freed": True, "was_busy": True, "is_kadro": True, "method": "graceful_shutdown"}

    pids = find_listening_pids(port)
    if pids:
        terminate_pids(pids)
    freed = _wait_until_closed(host, port, max(0.5, timeout))
    return {"freed": freed, "was_busy": True, "is_kadro": True, "method": "pid_kill", "pids": pids}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stop stale KadroPipeline instance occupying a port.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    args = parser.parse_args(argv)

    res = ensure_port_free(port=args.port, host=args.host)
    if res["was_busy"] and res["freed"]:
        print(f"Остановлен предыдущий экземпляр KadroPipeline на порту {args.port} ({res['method']}).")
        return 0
    if not res["freed"]:
        if res["method"] == "foreign_process":
            print(
                f"Внимание: порт {args.host}:{args.port} занят другим приложением (не KadroPipeline).",
                file=sys.stderr,
            )
        else:
            print(
                f"Внимание: не удалось освободить порт {args.host}:{args.port}.",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
